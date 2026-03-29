"""批量任务系统 Web API。

启动：python -m src.batch dashboard [--port 8080]
或者：uvicorn src.batch.api:app --port 8080

API 设计原则：
- /api/jobs: Job 生命周期管理（CRUD + 启动/停止）
- /api/templates: Prompt 模板管理
- /api/credits: 积分状态
- /api/models: 可用模型列表
- /api/pools: 号池信息
- /ws/logs: WebSocket 实时日志流
- / : 静态前端文件
"""

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import (
    FastAPI,
    HTTPException,
    UploadFile,
    File,
    Form,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

logger = logging.getLogger(__name__)

app = FastAPI(title="Aizex 批量任务面板", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ═══════════════════════════════════════════
# 全局状态
# ═══════════════════════════════════════════

# Job 存储目录
JOBS_DIR = Path.home() / ".aizex" / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# 上传文件暂存目录
UPLOADS_DIR = Path.home() / ".aizex" / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

# 运行中的 job（job_id -> RunningJob）
_running_jobs: Dict[str, "RunningJob"] = {}

# WebSocket 日志订阅者
_ws_clients: List[WebSocket] = []

# 预检缓存
_preflight_data: Dict = {"ready": False, "credits": None, "models": [], "timestamp": 0}


# 日志广播 handler
class WebSocketLogHandler(logging.Handler):
    """把日志广播到所有 WebSocket 客户端。"""

    def emit(self, record):
        try:
            msg = self.format(record)
            for ws in list(_ws_clients):
                asyncio.ensure_future(
                    _safe_ws_send(
                        ws,
                        json.dumps(
                            {
                                "type": "log",
                                "level": record.levelname,
                                "module": record.module,
                                "message": msg,
                                "timestamp": datetime.now().isoformat(),
                            }
                        ),
                    )
                )
        except Exception:
            pass


async def _safe_ws_send(ws: WebSocket, text: str):
    try:
        await ws.send_text(text)
    except Exception:
        if ws in _ws_clients:
            _ws_clients.remove(ws)


def setup_log_broadcast():
    """安装日志广播 handler。在 dashboard 启动时调用。"""
    handler = WebSocketLogHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(name)s] %(levelname)s: %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    for logger_name in ["src.batch", "src.browser"]:
        lg = logging.getLogger(logger_name)
        lg.addHandler(handler)


# ═══════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════


class RunningJob:
    """运行中的 Job 包装。"""

    def __init__(self, job_id: str, config_path: str, runner=None):
        self.job_id = job_id
        self.config_path = config_path
        self.runner = runner
        self.task: Optional[asyncio.Task] = None
        self.status = (
            "created"  # created / running / paused / completed / failed / stopped
        )
        self.started_at: Optional[str] = None
        self.finished_at: Optional[str] = None
        self.error: Optional[str] = None

    def to_dict(self) -> dict:
        result = {
            "job_id": self.job_id,
            "config_path": self.config_path,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }
        if self.runner:
            config = self.runner.config
            records = self.runner.history.load()
            result.update(
                {
                    "name": config.name,
                    "model": config.model,
                    "recipe": config.recipe,
                    "slots": config.slots,
                    "total_tasks": len(config.tasks),
                    "completed_tasks": len(
                        [r for r in records if r.status == "success"]
                    ),
                    "failed_tasks": len([r for r in records if r.status == "failed"]),
                    "credits": self.runner.credit_monitor.to_dict()
                    if hasattr(self.runner, "credit_monitor")
                    else None,
                }
            )
        return result


# ═══════════════════════════════════════════
# API 路由：Job 管理
# ═══════════════════════════════════════════


@app.get("/api/jobs")
async def list_jobs():
    """列出所有 Job（运行中 + 历史）。"""
    jobs = []

    # 运行中的 job
    for rj in _running_jobs.values():
        jobs.append(rj.to_dict())

    # 历史 job：扫描 JOBS_DIR + 用户最近的输出目录
    scan_dirs = [JOBS_DIR]
    for extra in ["batch_output", "batch_test"]:
        extra_dir = Path.home() / extra
        if extra_dir.exists():
            scan_dirs.append(extra_dir)

    seen_ids = set(_running_jobs.keys())
    for scan_dir in scan_dirs:
        for job_dir in sorted(scan_dir.iterdir(), reverse=True):
            if not job_dir.is_dir():
                continue
            config_file = None
            for name in ["job_config.yaml", "job_config.json"]:
                if (job_dir / name).exists():
                    config_file = job_dir / name
                    break
            if not config_file:
                continue
            job_id = job_dir.name
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            try:
                with open(config_file, encoding="utf-8") as f:
                    if str(config_file).endswith(".yaml"):
                        import yaml

                        config_data = yaml.safe_load(f)
                    else:
                        config_data = json.load(f)
                # 读取 history
                history_file = job_dir / "history.jsonl"
                records = []
                if history_file.exists():
                    with open(history_file, encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line:
                                records.append(json.loads(line))
                jobs.append(
                    {
                        "job_id": job_id,
                        "name": config_data.get("name", "untitled"),
                        "status": "completed",
                        "model": config_data.get("model", ""),
                        "recipe": config_data.get("recipe", ""),
                        "total_tasks": len(
                            config_data.get("tasks", config_data.get("files", []))
                        ),
                        "completed_tasks": sum(
                            1 for r in records if r.get("status") == "success"
                        ),
                        "failed_tasks": sum(
                            1 for r in records if r.get("status") == "failed"
                        ),
                        "config_path": str(config_file),
                        "output_dir": str(job_dir),
                    }
                )
            except Exception as e:
                logger.warning(f"读取 job {job_id} 失败: {e}")

    return {"jobs": jobs}


@app.post("/api/jobs")
async def create_job(
    name: str = Form(...),
    model: str = Form(...),
    recipe: str = Form("upload_and_process"),
    prompt: str = Form(""),
    prompt_template: str = Form(""),
    prompt_vars: str = Form("{}"),
    slots: int = Form(1),
    pools: str = Form(""),
    timeout_sec: int = Form(300),
    turns_per_session: int = Form(10),
    max_uploads_per_session: int = Form(20),
    output_dir: str = Form(""),
    tasks_meta: str = Form("[]"),
    files: List[UploadFile] = File(default=[]),
):
    """创建新 Job。接受表单数据 + 文件上传。"""
    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]

    if not output_dir:
        output_dir = str(JOBS_DIR / job_id)
    output_dir = os.path.expanduser(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    # 保存上传的文件
    saved_files = []
    upload_dir = Path(output_dir) / "uploaded_files"
    if files:
        upload_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            if f.filename:
                save_path = upload_dir / f.filename
                with open(save_path, "wb") as out:
                    content = await f.read()
                    out.write(content)
                saved_files.append(str(save_path))

    # 解析 pools
    if pools:
        pool_list = [int(p.strip()) for p in pools.split(",") if p.strip()]
    else:
        pool_list = list(range(slots))

    # 解析 prompt_vars
    try:
        vars_dict = json.loads(prompt_vars) if prompt_vars else {}
    except json.JSONDecodeError:
        vars_dict = {}

    # 构造 YAML 配置
    config = {
        "name": name,
        "slots": slots,
        "pools": pool_list,
        "timeout_sec": timeout_sec,
        "recipe": recipe,
        "defaults": {
            "model": model,
            "output_dir": output_dir,
            "turns_per_session": turns_per_session,
            "max_uploads_per_session": max_uploads_per_session,
        },
    }

    if prompt:
        config["defaults"]["prompt"] = prompt
    elif prompt_template:
        config["defaults"]["prompt_template"] = prompt_template
        if vars_dict:
            config["defaults"]["prompt_vars"] = vars_dict

    # 构造 tasks
    try:
        meta_list = json.loads(tasks_meta) if tasks_meta else []
    except json.JSONDecodeError:
        meta_list = []

    if meta_list:
        # 从前端传来的任务元数据构造 tasks
        file_map = {}  # filename → saved_path
        for saved in saved_files:
            file_map[os.path.basename(saved)] = saved

        config["tasks"] = []
        for m in meta_list:
            task = {}
            if m.get("filename") and m["filename"] in file_map:
                task["file"] = file_map[m["filename"]]
            if m.get("prompt"):
                task["prompt"] = m["prompt"]
            if m.get("model"):
                task["model"] = m["model"]
            if m.get("output_name"):
                task["output_name"] = m["output_name"]
            # 任务块
            if m.get("sub_prompts") and len(m["sub_prompts"]) > 0:
                task["prompts"] = [
                    {k: v for k, v in sp.items() if v} for sp in m["sub_prompts"]
                ]
            if (
                not task.get("file")
                and not task.get("prompt")
                and not task.get("prompts")
            ):
                task["prompt"] = prompt or "(待填写)"
            config["tasks"].append(task)
    elif saved_files:
        config["tasks"] = [{"file": f} for f in saved_files]
    else:
        config["tasks"] = [{"prompt": prompt or "(待填写)"}]

    # 保存 YAML
    import yaml

    config_path = os.path.join(output_dir, "job_config.yaml")
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)

    return {
        "job_id": job_id,
        "config_path": config_path,
        "output_dir": output_dir,
        "files_count": len(saved_files),
        "status": "created",
    }


@app.post("/api/jobs/{job_id}/start")
async def start_job(job_id: str, config_path: str = ""):
    """启动 Job。"""
    if job_id in _running_jobs and _running_jobs[job_id].status == "running":
        raise HTTPException(400, "Job 已在运行中")

    # 查找配置文件
    if not config_path:
        possible_yaml = JOBS_DIR / job_id / "job_config.yaml"
        possible_json = JOBS_DIR / job_id / "job_config.json"
        if possible_yaml.exists():
            config_path = str(possible_yaml)
        elif possible_json.exists():
            config_path = str(possible_json)

    if not config_path or not os.path.exists(config_path):
        raise HTTPException(404, f"配置文件不存在: {config_path}")

    from src.batch.runner import JobConfig, JobRunner

    try:
        config = JobConfig.from_file(config_path)
    except Exception as e:
        raise HTTPException(400, f"配置解析失败: {e}")

    runner = JobRunner(config)
    rj = RunningJob(job_id, config_path, runner)
    rj.status = "running"
    rj.started_at = datetime.now().isoformat()
    _running_jobs[job_id] = rj

    async def _run_wrapper():
        try:
            # 清理残留的浏览器锁文件，避免启动失败
            import glob

            for lock_file in glob.glob("/tmp/aizex-recovery-profile-*/SingletonLock"):
                try:
                    os.remove(lock_file)
                    logger.info(f"清理残留锁文件: {lock_file}")
                except OSError:
                    pass
            await runner.run()
            rj.status = "completed"
        except asyncio.CancelledError:
            rj.status = "stopped"
        except Exception as e:
            rj.status = "failed"
            rj.error = str(e)
            logger.error(f"Job {job_id} failed: {e}")
        finally:
            rj.finished_at = datetime.now().isoformat()
            for ws in list(_ws_clients):
                await _safe_ws_send(
                    ws,
                    json.dumps(
                        {
                            "type": "job_status",
                            "job_id": job_id,
                            "status": rj.status,
                        }
                    ),
                )

    rj.task = asyncio.create_task(_run_wrapper())

    return {"job_id": job_id, "status": "running"}


@app.post("/api/jobs/{job_id}/stop")
async def stop_job(job_id: str):
    """停止运行中的 Job。"""
    rj = _running_jobs.get(job_id)
    if not rj:
        raise HTTPException(404, "Job 不存在")
    if rj.status != "running":
        raise HTTPException(400, f"Job 状态为 {rj.status}，无法停止")

    if rj.task:
        rj.task.cancel()
    rj.status = "stopped"
    rj.finished_at = datetime.now().isoformat()

    return {"job_id": job_id, "status": "stopped"}


@app.get("/api/jobs/{job_id}")
async def get_job_detail(job_id: str):
    """获取 Job 详情（含任务列表和历史记录）。"""
    rj = _running_jobs.get(job_id)
    if rj:
        result = rj.to_dict()
        if rj.runner:
            raw_history = [
                {
                    "file": r.file,
                    "status": r.status,
                    "error": r.error,
                    "duration_sec": r.duration_sec,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "slot_id": r.slot_id,
                    "response_length": r.response_length,
                    "response_preview": r.response_preview,
                    "downloaded_files": r.downloaded_files,
                }
                for r in rj.runner.history.load()
            ]
            # 只保留本次 job 启动后的记录
            if rj.started_at:
                raw_history = [
                    h
                    for h in raw_history
                    if not h.get("started_at") or h["started_at"] >= rj.started_at
                ]
            result["history"] = raw_history
        return result

    # 从文件系统读取历史 job
    job_dir = JOBS_DIR / job_id
    if not job_dir.exists():
        raise HTTPException(404, "Job 不存在")

    config_file = job_dir / "job_config.json"
    if not config_file.exists():
        config_file = job_dir / "job_config.yaml"
    if not config_file.exists():
        raise HTTPException(404, "配置文件不存在")

    with open(config_file, encoding="utf-8") as f:
        if str(config_file).endswith(".yaml"):
            import yaml

            config_data = yaml.safe_load(f)
        else:
            config_data = json.load(f)

    history = []
    history_file = job_dir / "history.jsonl"
    if history_file.exists():
        with open(history_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    history.append(json.loads(line))

    return {
        "job_id": job_id,
        "config": config_data,
        "history": history,
        "output_dir": str(job_dir),
        "status": "completed",
    }


@app.get("/api/jobs/{job_id}/responses/{filename}")
async def get_response_file(job_id: str, filename: str):
    """获取任务回复文件内容。"""
    rj = _running_jobs.get(job_id)
    if rj and rj.runner:
        responses_dir = Path(rj.runner.config.output_dir) / "responses"
    else:
        responses_dir = JOBS_DIR / job_id / "responses"

    file_path = responses_dir / filename
    if not file_path.exists():
        raise HTTPException(404, "文件不存在")

    with open(file_path, encoding="utf-8") as f:
        content = f.read()

    return {"filename": filename, "content": content}


@app.post("/api/jobs/{job_id}/retry/{task_name}")
async def retry_task(job_id: str, task_name: str):
    """重跑指定任务。"""
    rj = _running_jobs.get(job_id)
    if rj and rj.runner:
        original_config = rj.runner.config
    else:
        job_dir = JOBS_DIR / job_id
        config_file = job_dir / "job_config.yaml"
        if not config_file.exists():
            config_file = job_dir / "job_config.json"
        if not config_file.exists():
            raise HTTPException(404, "原始配置不存在")

        from src.batch.runner import JobConfig

        original_config = JobConfig.from_file(str(config_file))

    # 找到目标任务
    target_task = None
    for task in original_config.tasks:
        if task.display_name == task_name:
            target_task = task
            break

    if not target_task:
        raise HTTPException(404, f"任务 '{task_name}' 不存在")

    # 构造 mini-job 配置
    import yaml

    retry_id = f"retry_{job_id}_{uuid.uuid4().hex[:4]}"
    retry_config = {
        "name": f"retry-{task_name}",
        "slots": 1,
        "pools": original_config.pools[:1],
        "timeout_sec": original_config.timeout_sec,
        "recipe": original_config.recipe,
        "defaults": {
            "model": target_task.model or original_config.model,
            "prompt": target_task.prompt,
            "output_dir": target_task.output_dir or original_config.output_dir,
        },
        "tasks": [
            {
                "file": target_task.primary_file if target_task.primary_file else None,
                "files": target_task.files if target_task.file_count > 1 else None,
                "prompt": target_task.prompt,
                "output_name": target_task.output_name or task_name,
            }
        ],
    }
    retry_config["tasks"][0] = {
        k: v for k, v in retry_config["tasks"][0].items() if v is not None
    }

    retry_dir = JOBS_DIR / retry_id
    retry_dir.mkdir(parents=True, exist_ok=True)
    config_path = retry_dir / "job_config.yaml"
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(retry_config, f, allow_unicode=True)

    return await start_job(retry_id, config_path=str(config_path))


# ═══════════════════════════════════════════
# API 路由：Prompt 模板
# ═══════════════════════════════════════════


@app.get("/api/templates")
async def api_list_templates():
    """列出所有可用的 Prompt 模板。"""
    from src.batch.templates.loader import list_templates

    return {"templates": list_templates()}


@app.get("/api/templates/{name}")
async def api_get_template(name: str):
    """获取单个模板详情。"""
    from src.batch.templates.loader import get_template

    t = get_template(name)
    if not t:
        raise HTTPException(404, f"模板 '{name}' 不存在")
    return t


@app.post("/api/templates")
async def api_save_template(
    name: str = Form(...),
    title: str = Form(""),
    description: str = Form(""),
    prompt: str = Form(...),
    recipe: str = Form("upload_and_process"),
):
    """保存用户自定义模板。"""
    import yaml

    user_dir = Path.home() / ".aizex" / "templates"
    user_dir.mkdir(parents=True, exist_ok=True)

    template_data = {
        "title": title or name,
        "description": description,
        "recipe": recipe,
        "prompt": prompt,
    }

    path = user_dir / f"{name}.yaml"
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(template_data, f, allow_unicode=True, default_flow_style=False)

    return {"name": name, "path": str(path), "status": "saved"}


@app.delete("/api/templates/{name}")
async def api_delete_template(name: str):
    """删除用户自定义模板（不能删除内置模板）。"""
    user_path = Path.home() / ".aizex" / "templates" / f"{name}.yaml"
    if user_path.exists():
        os.remove(user_path)
        return {"status": "deleted"}

    raise HTTPException(400, "只能删除用户自定义模板")


# ═══════════════════════════════════════════
# API 路由：积分和模型
# ═══════════════════════════════════════════


@app.get("/api/credits")
async def api_get_credits():
    """获取当前积分状态。"""
    for rj in _running_jobs.values():
        if rj.runner and hasattr(rj.runner, "credit_monitor"):
            return rj.runner.credit_monitor.to_dict()
    if _preflight_data.get("credits"):
        return _preflight_data["credits"]
    return {"status": "未初始化，请先运行预检", "is_paused": False}


@app.get("/api/models")
async def api_list_models():
    """获取可用模型列表及积分消耗。"""
    for rj in _running_jobs.values():
        if rj.runner and hasattr(rj.runner, "credit_monitor"):
            costs = rj.runner.credit_monitor._model_costs
            return {
                "models": [
                    {
                        "name": c.name,
                        "standard_cost": c.standard_cost,
                        "premium_cost": c.premium_cost,
                    }
                    for c in costs.values()
                ]
            }
    if _preflight_data.get("models"):
        return {"models": _preflight_data["models"]}
    return {"models": []}


@app.post("/api/preflight")
async def preflight(pool_id: int = Form(0)):
    """预检：启动一个临时 slot，加载模型列表和积分信息，然后关闭。

    用于：
    1. 验证号池可用
    2. 获取模型列表和积分消耗信息
    3. 前端初始化时调用一次
    """
    from src.batch.credits import CreditMonitor
    from src.batch.engine import SlotPool

    monitor = CreditMonitor()

    try:
        pool = SlotPool(num_slots=1, pool_indices=[pool_id])
        await pool.start()

        service = pool.get(0)
        if service:
            await monitor.load_model_costs(service)
            await monitor.refresh_credits(service)

        await pool.stop()

        _preflight_data["credits"] = monitor.to_dict()
        _preflight_data["models"] = [
            {
                "name": c.name,
                "standard_cost": c.standard_cost,
                "premium_cost": c.premium_cost,
            }
            for c in monitor._model_costs.values()
        ]
        _preflight_data["ready"] = True
        _preflight_data["timestamp"] = time.time()

        return {
            "status": "ok",
            "credits": _preflight_data["credits"],
            "models": _preflight_data["models"],
            "pool_id": pool_id,
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}


# ═══════════════════════════════════════════
# API 路由：文件上传
# ═══════════════════════════════════════════


@app.post("/api/upload")
async def upload_files(files: List[UploadFile] = File(...)):
    """上传文件到暂存目录，返回文件路径列表。"""
    saved = []
    for f in files:
        if f.filename:
            name = f"{int(time.time())}_{f.filename}"
            path = UPLOADS_DIR / name
            with open(path, "wb") as out:
                content = await f.read()
                out.write(content)
            saved.append(
                {"filename": f.filename, "path": str(path), "size": len(content)}
            )

    return {"files": saved}


# ═══════════════════════════════════════════
# API 路由：YAML 配置管理（步骤 12）
# ═══════════════════════════════════════════


@app.get("/api/jobs/{job_id}/config")
async def get_job_config(job_id: str):
    """获取 Job 的 YAML 配置。"""
    rj = _running_jobs.get(job_id)
    if rj:
        config_path = rj.config_path
    else:
        config_path = str(JOBS_DIR / job_id / "job_config.yaml")
        if not os.path.exists(config_path):
            config_path = str(JOBS_DIR / job_id / "job_config.json")

    if not os.path.exists(config_path):
        raise HTTPException(404, "配置文件不存在")

    with open(config_path, encoding="utf-8") as f:
        content = f.read()

    return {
        "config_path": config_path,
        "content": content,
        "format": "yaml" if config_path.endswith(".yaml") else "json",
    }


@app.put("/api/jobs/{job_id}/config")
async def update_job_config(job_id: str, content: str = Form(...)):
    """更新 Job 的 YAML 配置（Job 必须是非运行状态）。"""
    rj = _running_jobs.get(job_id)
    if rj and rj.status == "running":
        raise HTTPException(400, "Job 正在运行，无法修改配置")

    config_path = str(JOBS_DIR / job_id / "job_config.yaml")
    os.makedirs(os.path.dirname(config_path), exist_ok=True)

    import yaml

    try:
        yaml.safe_load(content)
    except yaml.YAMLError as e:
        raise HTTPException(400, f"YAML 格式错误: {e}")

    with open(config_path, "w", encoding="utf-8") as f:
        f.write(content)

    return {"status": "updated", "config_path": config_path}


# ═══════════════════════════════════════════
# API 路由：号池信息（步骤 13）
# ═══════════════════════════════════════════


@app.get("/api/pools")
async def api_list_pools():
    """获取可用号池信息。"""
    pools = [{"id": i, "label": f"Pool #{i}"} for i in range(16)]
    return {"pools": pools}


# ═══════════════════════════════════════════
# WebSocket：实时日志
# ═══════════════════════════════════════════


@app.websocket("/ws/logs")
async def ws_logs(websocket: WebSocket):
    """WebSocket 实时日志流。"""
    await websocket.accept()
    _ws_clients.append(websocket)
    logger.info(f"WebSocket 客户端连接，当前 {len(_ws_clients)} 个")

    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
    except WebSocketDisconnect:
        pass
    finally:
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
        logger.info(f"WebSocket 客户端断开，剩余 {len(_ws_clients)} 个")


# ═══════════════════════════════════════════
# 静态文件服务（前端）
# ═══════════════════════════════════════════

DASHBOARD_DIR = Path(__file__).parent / "dashboard"

if DASHBOARD_DIR.exists():
    app.mount(
        "/", StaticFiles(directory=str(DASHBOARD_DIR), html=True), name="dashboard"
    )


# ═══════════════════════════════════════════
# 启动入口
# ═══════════════════════════════════════════


def start_dashboard(host: str = "0.0.0.0", port: int = 8080):
    """启动面板服务。"""
    import uvicorn

    setup_log_broadcast()
    logger.info(f"面板启动: http://{host}:{port}")
    print(f"\n  🌐 面板地址: http://localhost:{port}\n")

    uvicorn.run(app, host=host, port=port, log_level="info")
