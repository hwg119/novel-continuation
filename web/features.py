# -*- coding: utf-8 -*-
"""工作台功能的 Web 路由；实际工作由 core 模块执行。"""
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Callable
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from core.config_manager import (APP_ROOT, get_embedding_config, get_llm_config,
                                 load_config, save_config)
from core.project_manager import (DEFAULT_PROJECT_SETTINGS, chapter_path, create_project,
                                  import_existing_project, list_chapter_files,
                                  load_project_settings, remove_project, save_project_settings,
                                  settings_for_chapter)
from core.utils import read_file
from core.plan_run_log import PlanRunLogger
from core.plan_continuity import check_plan_candidate, history_fingerprint
from web.jobs import JobStore


def approved_plan_review(project, number, plan, result):
    from core.plan_continuity import plan_continuity_status, plan_candidate_text

    review = result.get("continuity_review") or {}
    if review.get("chapter") != number or type(review.get("use_beats")) is not bool:
        raise HTTPException(409, "该规划尚未完成连续性检查，请重新生成或人工核对。")
    # 连续梗概保存时，后端会把梗概同步到 chapter_brief 并清空 beats；
    # 生成阶段的候选哈希可能基于临时输入，保存前按最终持久化形态重算。
    if not review.get("use_beats") and plan.get("chapter_synopsis"):
        review = dict(review)
        review["candidate"] = __import__("hashlib").sha256(
            plan_candidate_text(plan, False).encode()).hexdigest()
    status = plan_continuity_status(project, number, {**plan, "continuity_review": review},
                                    review["use_beats"])
    editorial = (result.get("planning_review") or {}).get("status")
    if status != "passed" or editorial in {"needs_review", "incomplete"}:
        raise HTTPException(409, "规划内容或承接正文已变化，或仍有问题待核对。")
    return review


class NamedConfig(BaseModel):
    name: str
    values: dict
    original_name: str = ""


class RenameConfig(BaseModel):
    new_name: str


class ConfigOrder(BaseModel):
    names: list[str] = []


class ProjectRequest(BaseModel):
    name: str = ""
    parent: str = ""
    path: str = ""
    template: str = "blank"


class RangeRequest(BaseModel):
    start: int
    end: int


class ChapterSearchRequest(BaseModel):
    query: str
    limit: int = 12


class ChapterExportRequest(BaseModel):
    numbers: list[int] = []


class GenerateRequest(BaseModel):
    number: int
    model_name: str = ""
    title: str = ""
    beats_limit: int | None = None
    use_beats: bool | None = None
    overwrite: bool = False
    regenerate_from_scratch: bool = False
    requirements: str = ""


class ChapterRequest(BaseModel):
    # 新规划默认输出连续章节梗概。旧分幕规划仍可由显式调用兼容。
    outline_only: bool = True
    plan_baseline: dict = Field(default_factory=dict)
    work_object: dict = Field(default_factory=dict)
    revision_source: dict | None = None
    number: int
    model_name: str = ""
    requirements: str = ""
    text: str = ""
    revision: str = ""
    preview: dict = {}
    revision_mode: Literal["local", "whole", "polish"] = "local"
    revision_baseline: Literal["current", "latest_candidate"] = "current"
    plan_revision_scope: Literal["local", "structural", "regenerate"] = "local"


class BlueprintGenerateRequest(BaseModel):
    model_name: str = ""
    requirements: str = Field(default="", max_length=12000)
    mode: Literal["create", "adjust", "regenerate"] = "create"


class NarrativeAnalysisRequest(BaseModel):
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    model_name: str = ""


class BlueprintSaveRequest(BaseModel):
    blueprint: dict = Field(default_factory=dict)


class BlueprintLockRequest(BaseModel):
    collection: Literal["facts", "phases", "arcs", "milestones", "chapter_roadmap"]
    key: str
    locked: bool


def _effective_revision_mode(requested: str, requirements: str) -> str:
    """Promote broad prose changes to whole-chapter output, including resumes."""
    if requested == "local" and re.search(
            r"整章(?:改写|重写|修订)|全文(?:改写|重写|修订)|输出完整正文|保留[五六七八九十\d]+幕结构",
            requirements or ""):
        return "whole"
    return requested


class MiscConfig(BaseModel):
    workspace_root: str = ""
    proxy_setting: dict = {}
    default_llm_config_name: str = ""
    last_embedding_config_name: str = ""


class LocalPickerRequest(BaseModel):
    mode: str = "directory"


def _planning_context(project_dir: str, settings: dict, chapter_number: int) -> str:
    """用已有摘要、分幕与正文结尾生成不绑定题材的规划上下文。"""
    from core.continuation import read_chapter_summary

    previous_number = int(chapter_number) - 1
    if previous_number < 1:
        return ""
    summaries = []
    for number in range(max(1, previous_number - 2), previous_number + 1):
        summary = read_chapter_summary(project_dir, number) or ""
        if summary:
            summaries.append((number, summary))

    completed = []
    end_states = []
    plans = settings.get("chapter_plans") or {}
    previous_plan = plans.get(str(previous_number), {}) if isinstance(plans, dict) else {}
    for beat in previous_plan.get("beats") or []:
        if not isinstance(beat, dict):
            continue
        name = str(beat.get("name") or "").strip()
        desc = str(beat.get("desc") or "").strip()
        if not desc:
            continue
        story = re.split(r"已知信息：|新增信息：|主要新增元素：|结尾状态：", desc, 1)[0]
        story = re.sub(r"^【[^】]*】\s*", "", story).strip()
        if story:
            completed.append(f"- {name + '：' if name else ''}{story[:260]}")
        marker = desc.find("结尾状态：")
        if marker >= 0:
            state = desc[marker + len("结尾状态："):].strip()
            if state:
                end_states.append(f"- {state[:300]}")

    previous_body = read_file(chapter_path(project_dir, previous_number))
    previous_tail = previous_body[-2400:]
    blocks = []
    latest_summary = next((text for number, text in reversed(summaries)
                           if number == previous_number), "")
    if latest_summary:
        blocks.append("【上一章摘要】\n" + latest_summary)
    older = [(number, text) for number, text in summaries if number != previous_number]
    if older:
        blocks.extend(f"【第{number}章摘要】\n{text}" for number, text in older)
    if previous_body:
        blocks.append(f"【第{previous_number}章正文开头定位】\n"
                      "以下是上一章开头，只用于定位早期时间和起始状态；下一章须从正文结尾的最新状态承接，不从此处重演。\n"
                      + previous_body[:600])
    if previous_tail:
        blocks.append("【上一章正文结尾】\n" + previous_tail)
    if not latest_summary:
        blocks.append("【上下文可用性提示】\n上一章没有有效摘要。正文开头与结尾为节选，未出现的信息不等于未发生；无法确定的日期使用相对时间，不猜测具体日期。")
    if completed and not previous_body:
        blocks.append("【上一章规划参考，非已发生事实】\n"
                      "以下为写作前的计划，不能据此认定事件已发生或状态仍有效；与正文、摘要冲突时舍弃。\n"
                      + "\n".join(completed)[:1200])
    return "\n\n".join(blocks)


def _write_required(marker: str | None = Header(None, alias="X-Novel-Workbench")):
    if marker != "1":
        raise HTTPException(403, "缺少本机工作台请求标识")


def register_features(app: FastAPI, workspace_root: str,
                      project_path: Callable[[str], str], existing_chapter,
                      jobs: JobStore, config_file: str | None):
    config_path = config_file or os.path.join(APP_ROOT, "config.json")

    def cfg():
        return load_config(config_path)

    @app.post("/api/local-picker", dependencies=[Depends(_write_required)])
    def local_picker(payload: LocalPickerRequest):
        if payload.mode not in ("directory", "project_file"):
            raise HTTPException(400, "选择类型无效")
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                if payload.mode == "directory":
                    chosen = filedialog.askdirectory(parent=root, title="选择工程目录")
                else:
                    chosen = filedialog.askopenfilename(
                        parent=root, title="选择 project.json", filetypes=[("工程设定", "project.json")])
            finally:
                root.destroy()
        except Exception as exc:
            raise HTTPException(501, f"本机文件夹选择不可用，请手动填写路径：{exc}") from exc
        if payload.mode == "project_file" and chosen:
            if Path(chosen).name.lower() != "project.json":
                raise HTTPException(400, "请选择 project.json")
            chosen = str(Path(chosen).parent)
        return {"path": chosen or ""}

    def llm(name: str = ""):
        config = cfg()
        if name and name not in config.get("llm_configs", {}):
            raise HTTPException(400, "模型配置不存在")
        value = get_llm_config(config, name or None)
        if not value:
            raise HTTPException(400, "未配置大模型")
        if str(value.get("interface_format", "")).lower() != "ollama" and not value.get("api_key"):
            raise HTTPException(400, "模型配置缺少 API Key")
        return value

    @app.get("/api/config")
    def get_config():
        config = cfg()
        for group in ("llm_configs", "embedding_configs"):
            for value in config.get(group, {}).values():
                value["has_api_key"] = bool(value.get("api_key"))
                value["api_key"] = ""
        return {key: config.get(key) for key in (
            "llm_configs", "embedding_configs", "default_llm_config_name", "last_llm_config_name",
            "last_embedding_config_name", "workspace_root", "proxy_setting", "developer_map_enabled")}

    @app.put("/api/config/misc", dependencies=[Depends(_write_required)])
    def save_misc(payload: MiscConfig):
        config = cfg()
        if payload.workspace_root and not Path(payload.workspace_root).is_dir():
            raise HTTPException(400, "工作目录不存在")
        default_llm = (payload.default_llm_config_name
                       or config.get("default_llm_config_name")
                       or config.get("last_llm_config_name"))
        if default_llm not in config.get("llm_configs", {}):
            raise HTTPException(400, "默认续写模型不存在")
        embedding_name = (payload.last_embedding_config_name
                          or config.get("last_embedding_config_name"))
        if embedding_name not in config.get("embedding_configs", {}):
            raise HTTPException(400, "当前向量模型不存在")
        config["workspace_root"] = payload.workspace_root
        config["proxy_setting"] = payload.proxy_setting
        config["default_llm_config_name"] = default_llm
        config["last_embedding_config_name"] = embedding_name
        if not save_config(config, config_path):
            raise HTTPException(500, "配置保存失败")
        return {"saved": True, "restart_required": True}

    @app.post("/api/config/{group}/{name}/test", dependencies=[Depends(_write_required)])
    def test_named_config(group: str, name: str):
        config = cfg()
        if group not in ("llm_configs", "embedding_configs") or name not in config.get(group, {}):
            raise HTTPException(404, "配置不存在")
        value = config[group][name]

        def work(update):
            update("正在测试模型连接")
            if group == "llm_configs":
                from core.continuation import ContinuationLLM
                return {"reply": ContinuationLLM(value).complete(
                    "请只回复 OK", num_predict=64, disable_thinking=True)[:200]}
            from embedding_adapters import create_embedding_adapter
            adapter = create_embedding_adapter(
                value.get("interface_format", ""), value.get("api_key", ""),
                value.get("base_url", ""), value.get("model_name", ""))
            return {"dimensions": len(adapter.embed_query("测试文本"))}

        # 模型连接测试无需工程；以 workspace 根目录存储任务状态。
        return jobs.start(workspace_root, "model_test", work)

    @app.get("/api/config/jobs/{job_id}")
    def config_job(job_id: str):
        job = jobs.get(workspace_root, job_id)
        if not job:
            raise HTTPException(404, "任务不存在")
        return job

    @app.put("/api/config/{group}", dependencies=[Depends(_write_required)])
    def save_named_config(group: str, payload: NamedConfig):
        if group not in ("llm_configs", "embedding_configs"):
            raise HTTPException(404, "未知配置类别")
        if not payload.name.strip():
            raise HTTPException(400, "配置名不能为空")
        config = cfg()
        name = payload.name.strip()
        original_name = payload.original_name.strip()
        configs = config.setdefault(group, {})
        if original_name and original_name != name:
            if original_name not in configs:
                raise HTTPException(404, "原配置不存在")
            if name in configs:
                raise HTTPException(409, "配置名称已存在")
            current = dict(configs[original_name])
            # 保存和重命名一次完成，避免前端先改名、再保存时留下复制项。
            config[group] = {name if key == original_name else key: value
                             for key, value in configs.items()}
            configs = config[group]
            last_key = ("last_llm_config_name" if group == "llm_configs"
                        else "last_embedding_config_name")
            if config.get(last_key) == original_name:
                config[last_key] = name
            if group == "llm_configs" and config.get("default_llm_config_name") == original_name:
                config["default_llm_config_name"] = name
        else:
            current = dict(configs.get(name, {}))
        thinking_mode = payload.values.get("thinking_mode")
        if group == "llm_configs" and thinking_mode not in (None, "auto", "provider_default"):
            raise HTTPException(400, "对话思考策略无效")
        allowed = {"interface_format", "base_url", "model_name", "api_key",
                   "temperature", "max_tokens", "timeout", "num_ctx", "retrieval_k",
                   "thinking_mode"}
        current.update({key: value for key, value in payload.values.items()
                        if key in allowed and (key != "api_key" or value)})
        current.pop("has_api_key", None)
        configs[name] = current
        if group == "llm_configs":
            config["last_llm_config_name"] = name
        elif config.get("last_embedding_config_name") not in configs:
            config["last_embedding_config_name"] = name
        if not save_config(config, config_path):
            raise HTTPException(500, "配置保存失败")
        return {"saved": True}

    @app.put("/api/config/{group}/order", dependencies=[Depends(_write_required)])
    def reorder_named_configs(group: str, payload: ConfigOrder):
        if group not in ("llm_configs", "embedding_configs"):
            raise HTTPException(404, "未知配置类别")
        config = cfg()
        configs = config.get(group, {})
        if len(payload.names) != len(configs) or set(payload.names) != set(configs):
            raise HTTPException(400, "排序列表与现有配置不一致，请刷新后重试")
        config[group] = {name: configs[name] for name in payload.names}
        if not save_config(config, config_path):
            raise HTTPException(500, "配置排序保存失败")
        return {"saved": True, "names": payload.names}

    @app.delete("/api/config/{group}/{name}", dependencies=[Depends(_write_required)])
    def delete_named_config(group: str, name: str):
        if group not in ("llm_configs", "embedding_configs"):
            raise HTTPException(404, "未知配置类别")
        config = cfg()
        if name not in config.get(group, {}):
            raise HTTPException(404, "配置不存在")
        if len(config[group]) <= 1:
            raise HTTPException(400, "至少保留一个配置")
        del config[group][name]
        last_key = "last_llm_config_name" if group == "llm_configs" else "last_embedding_config_name"
        if config.get(last_key) == name:
            config[last_key] = next(iter(config[group]))
        if group == "llm_configs" and config.get("default_llm_config_name") == name:
            config["default_llm_config_name"] = next(iter(config[group]))
        if not save_config(config, config_path):
            raise HTTPException(500, "配置删除失败")
        return {"deleted": True}

    @app.patch("/api/config/{group}/{name}", dependencies=[Depends(_write_required)])
    def rename_named_config(group: str, name: str, payload: RenameConfig):
        if group not in ("llm_configs", "embedding_configs"):
            raise HTTPException(404, "未知配置类别")
        new_name = payload.new_name.strip()
        if not new_name:
            raise HTTPException(400, "配置名不能为空")
        config = cfg()
        configs = config.get(group, {})
        if name not in configs:
            raise HTTPException(404, "配置不存在")
        if new_name != name and new_name in configs:
            raise HTTPException(409, "配置名称已存在")
        if new_name == name:
            return {"renamed": False, "name": name}
        # 重建字典以保留左侧配置列表原有顺序。
        config[group] = {new_name if key == name else key: value
                         for key, value in configs.items()}
        last_key = "last_llm_config_name" if group == "llm_configs" else "last_embedding_config_name"
        if config.get(last_key) == name:
            config[last_key] = new_name
        if group == "llm_configs" and config.get("default_llm_config_name") == name:
            config["default_llm_config_name"] = new_name
        if not save_config(config, config_path):
            raise HTTPException(500, "配置重命名失败")
        return {"renamed": True, "name": new_name}

    @app.post("/api/projects", dependencies=[Depends(_write_required)])
    def create_project_route(payload: ProjectRequest):
        try:
            path = create_project(workspace_root, payload.name, payload.parent or None, payload.template or "blank")
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"path": path}

    @app.post("/api/projects/import", dependencies=[Depends(_write_required)])
    def import_project_route(payload: ProjectRequest):
        try:
            target = Path(payload.path).expanduser()
            if target.is_file() and target.name.lower() == "project.json":
                target = target.parent
            if not (target / "chapters").is_dir():
                raise ValueError("所选目录缺少 chapters 文件夹，不是完整的小说工程")
            return {"path": import_existing_project(workspace_root, str(target))}
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/api/projects/{project_id}", dependencies=[Depends(_write_required)])
    def remove_project_route(project_id: str):
        path = project_path(project_id)
        return {"removed": remove_project(workspace_root, path), "files_kept": True}

    @app.get("/api/projects/{project_id}/settings")
    def get_settings(project_id: str):
        return load_project_settings(project_path(project_id))

    @app.put("/api/projects/{project_id}/settings", dependencies=[Depends(_write_required)])
    def put_settings(project_id: str, payload: dict):
        path = project_path(project_id)
        settings = load_project_settings(path)
        plans = payload.get("chapter_plans")
        if isinstance(plans, dict):
            old_plans = settings.get("chapter_plans") or {}
            for key, plan in plans.items():
                if isinstance(plan, dict):
                    plan.pop("continuity_review", None)
                    old_review = (old_plans.get(key) or {}).get("continuity_review")
                    if old_review:
                        plan["continuity_review"] = old_review
                # 连续章节梗概是当前规划时，旧分幕不能继续参与正文生成。
                if isinstance(plan, dict) and plan.get("chapter_synopsis") and not plan.get("use_beats"):
                    plan["beats"] = []
        current_number = str(payload.get("chapter_number") or settings.get("chapter_number") or "")
        current_plan = plans.get(current_number) if isinstance(plans, dict) else None
        if isinstance(current_plan, dict) and current_plan.get("chapter_synopsis") and not current_plan.get("use_beats"):
            current_plan["beats"] = []
        if job_id := payload.get("auto_plan_job"):
            number = int(payload.get("chapter_number") or 0)
            job = jobs.get(path, job_id)
            plan = plans.get(str(number)) if isinstance(plans, dict) else None
            if not isinstance(plan, dict) or not job or job.get("status") != "completed" or job.get("kind") != "plan":
                raise HTTPException(409, "找不到可自动保存的规划任务。")
            plan["continuity_review"] = approved_plan_review(path, number, plan, job.get("result") or {})
        allowed = set(DEFAULT_PROJECT_SETTINGS) | {
            "glossary", "glossary_hard_terms", "retrieval_in_continuation",
            "retrieval_k_for_continuation", "corpus_is_english",
            "use_previous_summaries", "summary_chars"}
        settings.update({key: value for key, value in payload.items() if key in allowed})
        if not save_project_settings(path, settings):
            raise HTTPException(500, "设定保存失败")
        return settings

    @app.get("/api/projects/{project_id}/story-blueprint")
    def get_story_blueprint(project_id: str):
        from core.story_blueprint import (blueprint_path, dismissed_blueprint_candidate_job,
                                          load_blueprint_candidate, load_story_blueprint,
                                          save_blueprint_candidate)
        path = project_path(project_id)
        pending = load_blueprint_candidate(path)
        candidate_error = ""
        if pending is None:
            dismissed_job = dismissed_blueprint_candidate_job(path)
            accepted_mtime = blueprint_path(path).stat().st_mtime if blueprint_path(path).is_file() else 0
            latest = next((job for job in jobs.list(path, limit=100)
                           if job.get("kind") == "story_blueprint"
                           and job.get("status") == "completed"
                           and isinstance((job.get("result") or {}).get("candidate"), dict)
                           and float(job.get("finished_epoch") or 0) > accepted_mtime), None)
            if latest and str(latest.get("id") or "") != dismissed_job:
                candidate = latest["result"]["candidate"]
                try:
                    save_blueprint_candidate(path, candidate, str(latest.get("id") or ""))
                    pending = load_blueprint_candidate(path)
                except ValueError as exc:
                    candidate_error = str(exc)
                    pending = None
        latest_directions = next((job for job in jobs.list(path, limit=100)
                                  if job.get("kind") == "story_blueprint_directions"
                                  and job.get("status") == "completed"
                                  and isinstance((job.get("result") or {}).get("directions"), list)
                                  and len((job.get("result") or {}).get("directions") or []) == 3), None)
        return {"exists": blueprint_path(path).is_file(),
                "blueprint": load_story_blueprint(path),
                "candidate": (pending or {}).get("candidate"),
                "candidate_job_id": (pending or {}).get("job_id", ""),
                "directions": ((latest_directions or {}).get("result") or {}).get("directions", []),
                "candidate_error": candidate_error}

    @app.delete("/api/projects/{project_id}/story-blueprint/candidate",
                dependencies=[Depends(_write_required)])
    def discard_story_blueprint_candidate(project_id: str):
        from core.story_blueprint import discard_blueprint_candidate
        discard_blueprint_candidate(project_path(project_id))
        return {"discarded": True}

    @app.put("/api/projects/{project_id}/story-blueprint/candidate",
             dependencies=[Depends(_write_required)])
    def put_story_blueprint_candidate(project_id: str, payload: BlueprintSaveRequest):
        from core.story_blueprint import load_blueprint_candidate, save_blueprint_candidate
        path = project_path(project_id)
        pending = load_blueprint_candidate(path)
        try:
            if not save_blueprint_candidate(path, payload.blueprint,
                                            str((pending or {}).get("job_id") or "")):
                raise ValueError("蓝图候选保存失败")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        saved = load_blueprint_candidate(path)
        return {"saved": True, "candidate": (saved or {}).get("candidate")}

    @app.put("/api/projects/{project_id}/story-blueprint/lock",
             dependencies=[Depends(_write_required)])
    def put_story_blueprint_lock(project_id: str, payload: BlueprintLockRequest):
        from core.story_blueprint import set_blueprint_item_lock
        try:
            return set_blueprint_item_lock(project_path(project_id), payload.collection,
                                           payload.key, payload.locked)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.put("/api/projects/{project_id}/story-blueprint", dependencies=[Depends(_write_required)])
    def put_story_blueprint(project_id: str, payload: BlueprintSaveRequest):
        from core.story_blueprint import (load_blueprint_candidate, load_story_blueprint,
                                          save_story_blueprint)
        path = project_path(project_id)
        blueprint = payload.blueprint
        pending = load_blueprint_candidate(path)
        pending_candidate = (pending or {}).get("candidate")
        if isinstance(pending_candidate, dict):
            submitted_rows = ((blueprint.get("plan") or {}).get("chapter_roadmap") or [])
            pending_rows = ((pending_candidate.get("plan") or {}).get("chapter_roadmap") or [])
            submitted_chapters = {row.get("chapter") for row in submitted_rows
                                  if isinstance(row, dict) and type(row.get("chapter")) is int}
            pending_chapters = {row.get("chapter") for row in pending_rows
                                if isinstance(row, dict) and type(row.get("chapter")) is int}
            # A page opened before server-side candidate recovery can still post
            # the old partial route.  Prefer the newer persisted candidate only
            # when it is a strict superset, preserving normal in-page edits.
            if submitted_chapters and submitted_chapters < pending_chapters:
                blueprint = pending_candidate
        try:
            if not save_story_blueprint(path, blueprint):
                raise ValueError("蓝图保存失败")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"saved": True, "blueprint": load_story_blueprint(path)}

    @app.get("/api/projects/{project_id}/story-blueprint/graph")
    def get_story_blueprint_graph(project_id: str):
        from core.story_blueprint import blueprint_graph_data
        return blueprint_graph_data(project_path(project_id))

    @app.get("/api/projects/{project_id}/narrative-analysis")
    def get_narrative_analysis(project_id: str, start: int, end: int):
        from core.narrative_analysis import load_narrative_analysis
        if start < 1 or end < start:
            raise HTTPException(400, "章节范围无效")
        result = load_narrative_analysis(project_path(project_id), start, end)
        return {"exists": result is not None, "analysis": result}

    @app.post("/api/projects/{project_id}/narrative-analysis",
              dependencies=[Depends(_write_required)])
    def extract_narrative_analysis(project_id: str, payload: NarrativeAnalysisRequest):
        from core.continuation import ContinuationLLM
        from core.narrative_analysis import generate_narrative_analysis
        path = project_path(project_id)
        model_cfg = llm(payload.model_name)

        def work(update):
            return {"analysis": generate_narrative_analysis(
                path, payload.start, payload.end, ContinuationLLM(model_cfg), progress=update)}

        return jobs.start(path, "narrative_analysis", work)

    @app.post("/api/projects/{project_id}/story-blueprint/directions",
              dependencies=[Depends(_write_required)])
    def generate_story_blueprint_directions(project_id: str,
                                            payload: BlueprintGenerateRequest):
        from core.continuation import ContinuationLLM
        from core.story_blueprint import generate_blueprint_directions
        path = project_path(project_id)
        settings = load_project_settings(path)
        model_cfg = llm(payload.model_name)

        def work(update, job_id):
            chapter_number = max((number for number, _, _ in list_chapter_files(path)), default=0)
            audit = PlanRunLogger(path, job_id, model_cfg.get("model_name", ""), chapter_number,
                                  secrets=(model_cfg.get("api_key", ""),))
            update("正在整理高层事实并构思不同架构", {"log_path": str(audit.path)})
            audit.write("blueprint_directions_started", requirements=payload.requirements)
            try:
                directions = generate_blueprint_directions(
                    path, settings, ContinuationLLM(model_cfg), payload.requirements,
                    audit=audit, progress=update)
                audit.write("blueprint_directions_completed", directions=directions)
                update("三种架构方向已生成，请选择后再展开完整蓝图")
                return {"directions": directions, "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("blueprint_directions_failed", error_type=type(exc).__name__,
                            error=str(exc))
                raise

        return jobs.start(path, "story_blueprint_directions", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/story-blueprint/generate",
              dependencies=[Depends(_write_required)])
    def generate_story_blueprint(project_id: str, payload: BlueprintGenerateRequest):
        from core.continuation import ContinuationLLM
        from core.story_blueprint import generate_blueprint_candidate, save_blueprint_candidate
        path = project_path(project_id)
        settings = load_project_settings(path)
        model_cfg = llm(payload.model_name)

        def work(update, job_id):
            chapter_number = max((number for number, _, _ in list_chapter_files(path)), default=0)
            audit = PlanRunLogger(path, job_id, model_cfg.get("model_name", ""), chapter_number,
                                  secrets=(model_cfg.get("api_key", ""),))
            update("正在整理已写章节事实与现有故事线", {"log_path": str(audit.path)})
            audit.write("blueprint_run_started", mode=payload.mode,
                        requirements=payload.requirements)
            try:
                candidate = generate_blueprint_candidate(
                    path, settings, ContinuationLLM(model_cfg), payload.requirements,
                    audit=audit, progress=update, mode=payload.mode)
                if not save_blueprint_candidate(path, candidate, job_id):
                    raise ValueError("蓝图候选稿暂存失败")
                audit.write("blueprint_run_completed", candidate=candidate)
                update("蓝图候选稿已生成；确认后才会保存")
                return {"candidate": candidate, "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("blueprint_run_failed", error_type=type(exc).__name__, error=str(exc))
                raise

        return jobs.start(path, "story_blueprint", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/plan", dependencies=[Depends(_write_required)])
    def suggest_plan(project_id: str, payload: ChapterRequest):
        from core.continuation import ContinuationLLM
        from core.planning_workflow import run_planning_workflow, planning_fingerprint
        from core.plan_run_log import PlanRunLogger
        path = project_path(project_id)
        project_settings = load_project_settings(path)
        settings = settings_for_chapter(project_settings, payload.number)
        settings.update({key: value for key, value in payload.preview.items()
                         if key in ("background", "extra_requirements", "chapter_brief",
                                    "chapter_requirements", "beats_per_chapter")})
        if payload.requirements.strip():
            settings['_planning_request'] = payload.requirements.strip()
        settings['_planning_mode'] = 'rebuild'
        history = history_fingerprint(path, payload.number)
        previous = _planning_context(path, project_settings, payload.number)
        from core.auto_wiki import wiki_context
        wiki = wiki_context(path, previous, before_chapter=payload.number)
        model_cfg = llm(payload.model_name)

        def checked(result, model, update, use_beats):
            plan = {**settings, **result}
            review = check_plan_candidate(path, payload.number, plan, use_beats, model, history, update)
            update("规划连续性检查已结束", review)
            return {**result, "continuity_review": review}

        if payload.outline_only:
            from core.continuation import _first_json_object
            from core.story_state import story_direction_context

            def draft_outline(update):
                update("正在拟定整章因果提纲")
                direction = story_direction_context(path, payload.number)
                direction.pop("recent_summaries", None)
                if int(direction["stored_state"].get("updated_through_chapter") or 0) >= payload.number:
                    direction.pop("stored_state")
                    direction["stored_state_is_current"] = False
                prompt = f"""为第 {payload.number} 章拟一段可直接指导整章写作的因果提纲。
写清开篇压力、人物选择和章末后果。让后续事件由前面的选择或后果引出。
提纲写成一段连贯文字，不分幕、不列逐场任务。沿用已确认的事实，避免自行确定未知身份或地点。
输出 JSON，包含 chapter_title（回目）和 chapter_brief（整章提纲）。

作品背景：{settings.get('background', '')}
本章现有方向：{settings.get('chapter_brief', '')}
本章要求：{settings.get('chapter_requirements', '')}
附加要求：{settings.get('extra_requirements', '')}
近期正文与摘要：{previous}
历史参考：{wiki}
截至前章的故事方向：{json.dumps(direction, ensure_ascii=False)}
"""
                model = ContinuationLLM(model_cfg)
                raw = model.complete(
                    prompt, system="你是长篇小说编辑，只输出 JSON。",
                    temperature=0.3, num_predict=1200, disable_thinking=True)
                result = _first_json_object(raw)
                brief = result.get("chapter_brief")
                if not isinstance(brief, str) or not brief.strip():
                    raise ValueError("模型未返回有效的整章提纲")
                return checked({"chapter_brief": brief.strip(), "chapter_synopsis": brief.strip(),
                                "chapter_title": str(result.get("chapter_title") or "")},
                               model, update, False)

            return jobs.start(path, "plan", draft_outline)

        def work(update, job_id):
            audit = PlanRunLogger(
                path, job_id, model_cfg.get("model_name", ""), payload.number,
                secrets=(model_cfg.get("api_key", ""),))
            update("已创建完整规划日志", {"log_path": str(audit.path)})
            update("已启用 LangGraph 规划流程", {"workflow_thread": job_id,
                   "model_name": payload.model_name, "chapter_number": payload.number})
            try:
                model = ContinuationLLM(model_cfg)
                result = run_planning_workflow(
                    path, job_id, model, lambda message: update(message), audit,
                    initial={"settings": settings, "chapter_number": payload.number,
                             "model_name": payload.model_name,
                             "num_beats": int(settings.get("beats_per_chapter") or 10),
                             "previous_context": previous, "wiki_history": wiki,
                             "fingerprint": planning_fingerprint(path, payload.number)})
                result = checked(result, model, update, True)
                audit.write("run_completed", result=result)
                return {**result, "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("run_failed", error_type=type(exc).__name__, error=str(exc))
                raise

        return jobs.start(path, "plan", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/plan/jobs/{job_id}/resume", dependencies=[Depends(_write_required)])
    def resume_plan(project_id: str, job_id: str, payload: dict):
        from core.continuation import ContinuationLLM
        from core.planning_workflow import read_planning_checkpoint, run_planning_workflow, planning_fingerprint
        path = project_path(project_id)
        job = jobs.get(path, job_id)
        if not job or job.get("kind") != "plan" or job.get("status") not in ("failed", "interrupted", "cancelled"):
            raise HTTPException(400, "仅失败或中断的章节规划任务可恢复")
        thread_id = next((event.get("data", {}).get("workflow_thread") for event in job.get("events", [])
                          if event.get("data", {}).get("workflow_thread")), job_id)
        try:
            state = read_planning_checkpoint(path, thread_id)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if payload.get("model_name") != state["model_name"]:
            raise HTTPException(400, "请确认原规划任务使用的模型")
        if planning_fingerprint(path, state["chapter_number"]) != state["fingerprint"]:
            raise HTTPException(409, "工程设定或近期正文、摘要已变化，请重新规划")
        model_cfg = llm(state["model_name"])
        history = history_fingerprint(path, state["chapter_number"])
        def work(update, new_job_id):
            audit = PlanRunLogger(path, new_job_id, model_cfg.get("model_name", ""),
                                  state["chapter_number"], secrets=(model_cfg.get("api_key", ""),))
            update("从 LangGraph 检查点继续规划", {"workflow_thread": thread_id,
                   "model_name": state["model_name"], "chapter_number": state["chapter_number"],
                   "log_path": str(audit.path)})
            model = ContinuationLLM(model_cfg)
            result = run_planning_workflow(path, thread_id, model,
                                           lambda message: update(message), audit)
            result["continuity_review"] = check_plan_candidate(
                path, state["chapter_number"], {**state["settings"], **result}, True, model, history, update)
            audit.write("run_completed", result=result)
            return {**result, "resumed": True}
        return jobs.start(path, "plan", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/plan/jobs/{job_id}/apply", dependencies=[Depends(_write_required)])
    def apply_recovered_plan(project_id: str, job_id: str):
        from core.planning_workflow import read_planning_checkpoint, planning_fingerprint
        path = project_path(project_id)
        job = jobs.get(path, job_id)
        if not job or job.get("kind") != "plan" or job.get("status") != "completed" or not (job.get("result") or {}).get("resumed"):
            raise HTTPException(400, "仅完成的恢复规划可在此保存")
        result = job["result"]
        state = read_planning_checkpoint(path, result["workflow_thread"])
        if planning_fingerprint(path, state["chapter_number"]) != state["fingerprint"]:
            raise HTTPException(409, "工程设定或近期正文、摘要已变化，请核对后重新规划")
        settings = load_project_settings(path)
        number = state["chapter_number"]
        plan = {key: state["settings"].get(key, "") for key in ("chapter_brief", "chapter_requirements")}
        plan['planning_input_origin'] = {'kind':'task_request',
            'request':str(state['settings'].get('_planning_request') or ''), 'source_job':job_id}
        plan.update({key: result[key] for key in
                     ("chapter_title", "beats", "chapter_strategy", "progress_review", "planning_review")
                     if key in result})
        plan["continuity_review"] = approved_plan_review(path, number, plan, result)
        settings.setdefault("chapter_plans", {})[str(number)] = plan
        if int(settings.get("chapter_number") or 0) == number:
            settings.update({key: plan[key] for key in ("chapter_title", "beats")})
        if not save_project_settings(path, settings):
            raise HTTPException(500, "规划保存失败")
        return {"chapter_number": number, "saved": True}

    @app.get("/api/projects/{project_id}/plan/logs/{job_id}")
    def plan_log(project_id: str, job_id: str):
        from core.plan_run_log import read_plan_run_log
        try:
            return {"id": job_id, "entries": read_plan_run_log(
                project_path(project_id), job_id)}
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "规划日志不存在")

    @app.post("/api/projects/{project_id}/plan/revise", dependencies=[Depends(_write_required)])
    def revise_plan(project_id: str, payload: ChapterRequest):
        from core.continuation import ContinuationLLM, revise_chapter_plan
        from core.auto_wiki import wiki_context
        path = project_path(project_id)
        project_settings = load_project_settings(path)
        settings = settings_for_chapter(project_settings, payload.number)
        settings.update({key: value for key, value in payload.preview.items()
                         if key in ("background", "extra_requirements", "chapter_brief",
                                    "chapter_requirements", "beats_per_chapter",
                                    "chapter_title", "beats")})
        current_beats = settings.get("beats") or []
        target_count = payload.preview.get('_target_beat_count')
        if target_count is not None and (type(target_count) is not int or not 1 <= target_count <= 12):
            raise HTTPException(400, "目标幕数必须为 1～12")
        if target_count is not None:
            num_beats = target_count
            settings['_fixed_beat_count'] = target_count
        elif payload.plan_revision_scope in {"structural", "regenerate"}:
            # A full rebuild starts from the configured ceiling, not the old
            # candidate's count.  The model is free to return fewer scenes.
            num_beats = int(settings.get("beats_per_chapter") or 10)
        else:
            num_beats = len(current_beats) or int(settings.get("beats_per_chapter") or 10)
        history = history_fingerprint(path, payload.number)
        previous = _planning_context(path, project_settings, payload.number)
        wiki = wiki_context(path, previous, before_chapter=payload.number)
        model_cfg = llm(payload.model_name)
        def work(update, job_id):
            audit = PlanRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  payload.number, secrets=(model_cfg.get("api_key", ""),))
            update("正在使用规划 Skill 按问题修订", {"log_path": str(audit.path),
                   "model_name": model_cfg.get("model_name", "")})
            if payload.plan_baseline:
                audit.write('planning_baseline', **payload.plan_baseline)
                update('修订基准：' + str(payload.plan_baseline.get('label', '')), payload.plan_baseline)
            if payload.work_object:
                audit.write('work_object_selected', **payload.work_object)
            model = ContinuationLLM(model_cfg)
            result = revise_chapter_plan(settings, model, num_beats,
                                       payload.requirements, previous, wiki,
                                       progress=lambda message: update(message), audit=audit,
                                       revision_scope=payload.plan_revision_scope,
                                       project_dir=path)
            result["continuity_review"] = check_plan_candidate(
                path, payload.number, {**settings, **result},
                bool(result.get("beats")), model, history, update)
            if not result.get("beats") and result["continuity_review"].get("status") == "passed":
                review = result.get("planning_review") or {}
                result["planning_review"] = {**review, "status": "passed",
                                              "source": review.get("source", "synopsis_revision")}
            audit.write("plan_continuity", review=result["continuity_review"])
            return result
        return jobs.start(path, "plan_revision", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/book-rules", dependencies=[Depends(_write_required)])
    def suggest_rules(project_id: str, payload: ChapterRequest):
        from core.book_rules import extract_book_rules
        from core.continuation import ContinuationLLM
        path = project_path(project_id)
        settings = load_project_settings(path)
        settings.update({key: value for key, value in payload.preview.items()
                         if key in ("background", "character_voices", "extra_requirements",
                                    "source_novel")})
        return jobs.start(path, "book_rules", lambda update: (
            update("正在提取全书规则") or extract_book_rules(
                path, ContinuationLLM(llm(payload.model_name)), settings)))

    @app.post("/api/projects/{project_id}/corpus", dependencies=[Depends(_write_required)])
    async def import_corpus(project_id: str, files: list[UploadFile] = File(...),
                            heading_pattern: str = Form(""), replace: bool = Form(False)):
        from core.corpus import prepare_corpus
        path = project_path(project_id)
        if list_chapter_files(path) and not replace:
            raise HTTPException(409, "工程已有章节；请明确选择覆盖并先备份")
        uploads = []
        staging = Path(tempfile.mkdtemp(prefix="corpus_upload_", dir=path))
        try:
            for index, file in enumerate(files):
                target = staging / f"{index}_{Path(file.filename or 'source.txt').name}"
                with target.open("wb") as stream:
                    while chunk := await file.read(1024 * 1024):
                        stream.write(chunk)
                uploads.append(str(target))
        except Exception:
            shutil.rmtree(staging)
            raise

        def work(update):
            try:
                if replace and list_chapter_files(path):
                    backup = Path(path) / "runs" / "import_backups" / time.strftime("%Y%m%d_%H%M%S")
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(Path(path) / "chapters", backup)
                    update("旧章节已备份", {"path": str(backup)})
                update("正在切分母本")
                return prepare_corpus(uploads, str(Path(path) / "chapters"), heading_pattern)
            finally:
                shutil.rmtree(staging, ignore_errors=True)

        return jobs.start(path, "corpus", work)

    @app.get("/api/projects/{project_id}/vectors")
    def vector_info(project_id: str):
        from core.vectorstore import count_segments, indexed_chapters, vectorstore_health
        path = project_path(project_id)
        chapters = indexed_chapters(path)
        return {"segments": count_segments(path), "health": vectorstore_health(path),
                "indexed_chapters": chapters,
                "first_indexed_chapter": chapters[0] if chapters else None,
                "last_indexed_chapter": chapters[-1] if chapters else None}

    @app.post("/api/projects/{project_id}/vectors", dependencies=[Depends(_write_required)])
    def build_vectors(project_id: str, payload: RangeRequest):
        from core.knowledge import replace_chapter_vector
        from core.vectorstore import count_segments, indexed_chapters
        path = project_path(project_id)
        files = [(n, p) for n, _, p in list_chapter_files(path)
                 if payload.start <= n <= payload.end]
        if not files:
            raise HTTPException(400, "章号范围内没有章节")
        embedding = get_embedding_config(cfg())

        def work(update):
            total = 0
            existed = set(indexed_chapters(path))
            replaced = 0
            appended = 0
            for index, (number, source) in enumerate(files, 1):
                action = "replace" if number in existed else "append"
                segments = replace_chapter_vector(
                    embedding.get("api_key", ""), embedding.get("base_url", ""),
                    embedding.get("interface_format", ""), embedding.get("model_name", ""),
                    number, source, path)
                if segments <= 0:
                    raise ValueError(f"第 {number} 章未生成有效向量分段，请检查向量模型配置")
                total += segments
                if action == "replace":
                    replaced += 1
                else:
                    appended += 1
                update(f"已处理 {index}/{len(files)} 章",
                       {"chapter": number,
                        "action": "替换" if action == "replace" else "追加",
                        "chapter_segments": segments, "segments": total})
            return {"segments": count_segments(path), "processed_chapters": len(files),
                    "replaced_chapters": replaced, "appended_chapters": appended}

        return jobs.start(path, "vectors", work)

    @app.delete("/api/projects/{project_id}/vectors", dependencies=[Depends(_write_required)])
    def clear_vectors(project_id: str):
        from core.vectorstore import clear_vector_store
        path = project_path(project_id)
        return {"cleared": clear_vector_store(path)}

    @app.post("/api/projects/{project_id}/search/chapters")
    def search_chapters(project_id: str, payload: ChapterSearchRequest):
        """使用现有向量库执行正文混合检索，不修改工程内容。"""
        from embedding_adapters import create_embedding_adapter
        from core.vectorstore import (glossary_terms_for_query, hybrid_search,
                                      vectorstore_health)
        path = project_path(project_id)
        query = payload.query.strip()
        if not query:
            raise HTTPException(400, "请输入要查找的内容")
        if len(query) > 500:
            raise HTTPException(400, "检索内容不能超过 500 字")
        health = vectorstore_health(path)
        if not health.get("healthy"):
            raise HTTPException(400, "当前向量库不可用，请先在“工程与母本”中构建或修复")
        embedding = get_embedding_config(cfg())
        settings = load_project_settings(path)
        corpus_is_english = bool(settings.get("corpus_is_english"))
        required, optional = glossary_terms_for_query(
            query, settings.get("glossary") or {}, source_query=query,
            corpus_is_english=corpus_is_english,
            hard_terms=settings.get("glossary_hard_terms") or [])
        try:
            adapter = create_embedding_adapter(
                embedding.get("interface_format", ""), embedding.get("api_key", ""),
                embedding.get("base_url", "") or "http://localhost:11434/api",
                embedding.get("model_name", ""))
            rows = hybrid_search(
                adapter, query, path, k=max(1, min(int(payload.limit or 12), 30)),
                required_terms=required, optional_terms=optional,
                semantic_weight=0.8, fallback_to_semantic=True)
        except Exception as exc:
            raise HTTPException(
                400, f"向量搜索失败，请检查当前向量模型配置：{exc}") from exc
        maximum = max((float(row.get("score") or 0) for row in rows), default=0.0)
        results = []
        for row in rows:
            score = float(row.get("score") or 0)
            results.append({
                "chapter": int(row.get("chapter") or 0),
                "segment": int(row.get("seg_index") or 0) + 1,
                "text": str(row.get("text") or ""),
                "relevance": round(score / maximum * 100) if maximum > 0 else 0,
                "semantic_score": row.get("semantic_score"),
                "matched_terms": row.get("matched_terms") or [],
                "constraint_mode": row.get("constraint_mode") or "none",
            })
        return {"query": query, "count": len(results), "results": results,
                "required_terms": required, "optional_terms": optional}

    @app.post("/api/projects/{project_id}/generate", dependencies=[Depends(_write_required)])
    def generate(project_id: str, payload: GenerateRequest):
        from core.continuation import ContinuationLLM, generate_chapter
        from core.chapter_revision import save_revision_snapshot
        from core.draft_review import save_review_session
        from core.story_review import review_generation_continuity
        path = project_path(project_id)
        settings = settings_for_chapter(load_project_settings(path), payload.number)
        if payload.regenerate_from_scratch:
            # A full regeneration may keep the chapter's high-level direction,
            # but must not inherit accumulated revision instructions as a
            # scene-by-scene reconstruction recipe.
            settings['chapter_requirements'] = ''
            settings['_regenerate_from_scratch'] = True
        beats = settings.get("beats") or []
        if payload.requirements.strip():
            settings['chapter_requirements'] = (str(settings.get('chapter_requirements') or '')
                                                + '\n' + payload.requirements.strip()).strip()
        brief = str(settings.get("chapter_brief") or "").strip()
        use_beats = payload.use_beats
        if use_beats is None:
            # 连续章节梗概是默认入口。只有明确指定分幕或传入分幕上限时，
            # 才使用旧的逐幕生成流程。
            use_beats = bool(payload.beats_limit)
        if use_beats:
            if not beats:
                raise HTTPException(400, "请先填写可选分幕")
            if payload.beats_limit:
                beats = beats[:payload.beats_limit]
        else:
            if not brief:
                # 对话中直接启动续写时，当前请求本身可能已经包含完整的
                # 章节规划；无需强制用户先跳转页面重复填写一次。
                if payload.requirements.strip():
                    brief = payload.requirements.strip()
                    settings["chapter_brief"] = brief
                elif beats:
                    brief = "；".join(str(item.get("desc") or item.get("name") or "").strip()
                                      for item in beats if isinstance(item, dict))
                    settings["chapter_brief"] = brief
                else:
                    raise HTTPException(400, "请先填写整章提纲")
            beats = []
            settings["beats"] = []
            settings["chapter_generation_mode"] = "natural_chapter"
        chapter_file = Path(chapter_path(path, payload.number))
        if chapter_file.exists() and not payload.overwrite:
            raise HTTPException(409, "章节已存在；如需重新生成，请明确允许覆盖")
        model_cfg = llm(payload.model_name)
        embedding = get_embedding_config(cfg()) if settings.get("retrieval_in_continuation") else None

        def work(update):
            model = ContinuationLLM(model_cfg)
            warnings = []

            def check_continuity(stage, candidate):
                label = ("分幕" if use_beats else "整章提纲") if stage == "plan" else "正文"
                sources, issues = review_generation_continuity(
                    path, payload.number, candidate, model, progress=lambda message: update(message))
                for issue in issues:
                    details = {**issue, "stage": stage}
                    prior_chapters = sorted({cite["chapter"] for cite in issue["citations"]
                                             if cite["source_id"] != "T01" and cite["chapter"] is not None})
                    references = "、".join(f"第 {number} 章" for number in prior_chapters)
                    note = f"{label}连续性检查：{issue['problem']}"
                    if references:
                        note += f"（依据：{references}）"
                    update(note, details)
                    # 规划阶段允许引入本章首次出场的人物；只要正文阶段
                    # 能通过最短交代建立关系，就不应因为“旧章没出现过”
                    # 直接终止整章生成。正文中的高严重度冲突仍然拦截。
                    if (stage != "plan" and
                            issue["kind"] == "conflict" and issue.get("severity") == "high"
                            and issue.get("dimension") != "presence"):
                        raise ValueError(f"{note}。{issue['suggestion']}")
                    warnings.append(details)
                if stage == "plan" and sources:
                    evidence = [{"chapter": row["chapter"], "text": row["text"]} for row in sources]
                    return ("\n\n【连续性资料】\n以下是旧章片段。仅沿用已交代的状态。"
                            "人物身份、就读或居住状态发生变化时，须交代来由。"
                            "未确认的信息不得写成既有事实。\n"
                            + json.dumps({"旧章": evidence, "提纲提醒": issues}, ensure_ascii=False))

            if chapter_file.exists():
                save_revision_snapshot(path, payload.number, chapter_file.read_text(encoding="utf-8"))
                update("旧章节已留存快照")
            result = generate_chapter(
                path, settings, model, chapter_number=payload.number,
                chapter_title=payload.title or settings.get("chapter_title") or "",
                beats=beats, embedding_cfg=embedding,
                progress=lambda stage, data: update(stage, data), continuity_check=check_continuity)
            result["continuity_warnings"] = warnings
            from core.story_blueprint import invalidate_story_blueprint
            invalidate_story_blueprint(path, payload.number)
            save_review_session(path, payload.number, result["chapter_title"], result["beat_drafts"])
            # 工程已有向量库时，生成完成即按章替换，避免新章无法被后续 RAG 检索。
            store = Path(path) / "vectorstore"
            if (store / "vectors.faiss").is_file() and (store / "meta.db").is_file():
                try:
                    from core.knowledge import replace_chapter_vector
                    vector_cfg = get_embedding_config(cfg())
                    update(f"正在更新第 {payload.number} 章向量", {"chapter": payload.number})
                    segments = replace_chapter_vector(
                        vector_cfg.get("api_key", ""), vector_cfg.get("base_url", ""),
                        vector_cfg.get("interface_format", ""), vector_cfg.get("model_name", ""),
                        payload.number, str(chapter_file), path, chapter_text=result["text"])
                    if segments <= 0 and result["text"].strip():
                        raise ValueError("未生成有效向量分段")
                    result["vector_segments"] = segments
                    update(f"第 {payload.number} 章向量已更新",
                           {"chapter": payload.number, "segments": segments})
                except Exception as exc:
                    result["vector_segments"] = None
                    result["vector_error"] = str(exc)
                    update(f"第 {payload.number} 章正文已保存，但向量更新失败",
                           {"chapter": payload.number, "error": str(exc)})
            else:
                result["vector_segments"] = None
            result["chapter_text"] = result.get("text", "")
            return {key: value for key, value in result.items() if key not in ("beat_drafts",)}

        return jobs.start(path, "generate", work)

    @app.get("/api/projects/{project_id}/chapters/{number}/review")
    def get_review(project_id: str, number: int):
        from core.draft_review import load_review_session
        return load_review_session(project_path(project_id), number) or {"sections": []}

    @app.put("/api/projects/{project_id}/chapters/{number}/review",
             dependencies=[Depends(_write_required)])
    def put_review(project_id: str, number: int, payload: dict):
        from core.draft_review import save_review_session
        path = project_path(project_id)
        sections = payload.get("sections")
        if not isinstance(sections, list):
            raise HTTPException(400, "分幕状态无效")
        saved = save_review_session(path, number, str(payload.get("title") or ""), sections)
        return {"saved": saved}

    @app.get("/api/projects/{project_id}/chapters/{number}/summary")
    def get_chapter_summary(project_id: str, number: int):
        from core.continuation import validate_chapter_summary
        path, _chapter_file = existing_chapter(project_id, number)
        summary_file = Path(path) / "chapters" / f"chapter_summary_{number}.txt"
        text = summary_file.read_text(encoding="utf-8").strip() if summary_file.exists() else ""
        issues = validate_chapter_summary(text)
        return {"number": number, "text": text, "exists": summary_file.exists(),
                "valid": not issues, "issues": issues}

    @app.get("/api/projects/{project_id}/chapters/{number}/context-summary")
    def get_context_summary(project_id: str, number: int):
        from core.continuation import read_book_overview, load_previous_summaries
        path = project_path(project_id)
        return {"number": number, "book_overview": read_book_overview(path),
                "recent_summaries": [{"chapter": n, "text": text}
                                     for n, text in load_previous_summaries(path, number)[-5:]]}

    @app.post("/api/projects/{project_id}/chapters/{number}/summary",
              dependencies=[Depends(_write_required)])
    def regenerate_chapter_summary(project_id: str, number: int, payload: ChapterRequest):
        from core.continuation import (DEFAULT_SUMMARY_CHARS, ContinuationLLM, generate_chapter_summary,
                                       validate_chapter_summary, write_chapter_summary)
        path, chapter_file = existing_chapter(project_id, number)
        settings = load_project_settings(path)
        max_chars = int(settings.get("summary_chars", DEFAULT_SUMMARY_CHARS)
                        or DEFAULT_SUMMARY_CHARS)
        model_cfg = llm(payload.model_name)

        def work(update):
            update(f"正在重新生成第 {number} 章摘要")
            summary = generate_chapter_summary(
                ContinuationLLM(model_cfg), chapter_file.read_text(encoding="utf-8"), max_chars)
            issues = validate_chapter_summary(summary)
            if issues:
                raise ValueError("摘要生成未通过：" + "；".join(issues))
            write_chapter_summary(path, number, summary)
            update(f"第 {number} 章摘要已更新", {"chars": len(summary)})
            return {"number": number, "text": summary, "valid": True, "issues": []}

        return jobs.start(path, "summary", work)

    @app.get("/api/projects/{project_id}/chapters/{number}/learning/{level}")
    def get_learning_edition(project_id: str, number: int, level: str, load: str = 'light'):
        from core.learning_edition import read_learning_edition
        path, chapter_file = existing_chapter(project_id, number)
        try:
            return read_learning_edition(
                path, number, level, chapter_file.read_text(encoding="utf-8"), load=load)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/projects/{project_id}/chapters/{number}/learning/{level}",
              dependencies=[Depends(_write_required)])
    def create_learning_edition(project_id: str, number: int, level: str, payload: dict):
        from core.continuation import ContinuationLLM
        from core.learning_edition import LEVELS, LOADS, generate_learning_edition
        load = str(payload.get('load') or 'light')
        if load not in LOADS: raise HTTPException(400, '学习负担无效')
        if level not in LEVELS:
            raise HTTPException(400, "英语学习级别无效")
        path, chapter_file = existing_chapter(project_id, number)
        model_cfg = llm(str(payload.get("model_name") or ""))

        def work(update):
            update(f"正在生成第 {number} 章{LEVELS[level]['label']}英语学习版",
                   {"chapter": number, "level": level,
                    "model": model_cfg.get("model_name", "")})
            return generate_learning_edition(
                path, number, chapter_file.read_text(encoding="utf-8"), level,
                ContinuationLLM(model_cfg), progress=update, load=load)

        return jobs.start(path, "learning", work)

    @app.post("/api/projects/{project_id}/chapters/{number}/learning/{level}/export",
              dependencies=[Depends(_write_required)])
    def export_learning_word(project_id: str, number: int, level: str, payload: dict):
        from core.chapter_export import export_learning_docx
        from core.chapter_illustration import illustration_path
        from core.learning_edition import LEVELS, read_learning_edition
        if level not in LEVELS:
            raise HTTPException(400, "英语学习级别无效")
        mode = str(payload.get("mode") or "inline")
        if mode not in ("inline", "endnotes", "exercise"):
            raise HTTPException(400, "学习版 Word 模式无效")
        path, chapter_file = existing_chapter(project_id, number)
        text = chapter_file.read_text(encoding="utf-8")
        from core.learning_edition import LOADS
        load = str(payload.get('load') or 'light')
        if load not in LOADS: raise HTTPException(400, '学习负担无效')
        edition = read_learning_edition(path, number, level, text, load=load)
        if not edition.get("valid"):
            raise HTTPException(400, "请先生成与当前正文一致的英语学习版")
        title = text.partition("\n")[0]
        image = illustration_path(path, number)
        svg = (image.read_text(encoding="utf-8")
               if bool(payload.get("include_illustration", True)) and image.is_file() else None)
        target = Path(path) / "exports" / f"chapter_{number}_learning_{level}_{load}_{mode}.docx"
        return export_learning_docx(
            title, edition, str(target), chapter_number=number, mode=mode,
            include_vocabulary=bool(payload.get("include_vocabulary", True)),
            illustration_svg=svg)

    @app.get("/api/projects/{project_id}/chapters/{number}/learning/{level}/export/{mode}")
    def download_learning_word(project_id: str, number: int, level: str, mode: str, load: str = 'light'):
        from core.learning_edition import LEVELS
        if level not in LEVELS or mode not in ("inline", "endnotes", "exercise"):
            raise HTTPException(404, "英语学习版 Word 不存在")
        path = project_path(project_id)
        from core.learning_edition import LOADS
        if load not in LOADS: raise HTTPException(400, '学习负担无效')
        target = Path(path) / "exports" / f"chapter_{number}_learning_{level}_{load}_{mode}.docx"
        if not target.is_file():
            raise HTTPException(404, "请先生成英语学习版 Word")
        return FileResponse(target, filename=target.name)

    @app.post("/api/projects/{project_id}/revise", dependencies=[Depends(_write_required)])
    def revise(project_id: str, payload: ChapterRequest):
        from core.chapter_revision import chapter_body
        from core.continuation import ContinuationLLM
        from core.revision_workflow import run_revision_workflow
        path, chapter_file = existing_chapter(project_id, payload.number)
        source_file = chapter_file.read_text(encoding="utf-8")
        source = chapter_body(payload.text or source_file, source_file.splitlines()[0])
        original_source = chapter_body(source_file, source_file.splitlines()[0])
        baseline_job = None
        if payload.revision_source is not None:
            chosen = payload.revision_source
            if (not isinstance(chosen.get('text'),str) or not chosen['text'].strip()
                    or str(chosen.get('original_source') or '').strip() != original_source.strip()):
                raise HTTPException(409, '选定候选对应的正文已变化，请重新核对工作对象')
            source = chosen['text']
        elif payload.revision_baseline == "latest_candidate" and (not payload.text or source.strip() == original_source.strip()):
            from web.revision_baseline import latest_candidate
            baseline_job = latest_candidate(path, payload.number, original_source)
            if baseline_job:
                source = baseline_job['result']['candidate']
        else:
            original_source = source
        requirements = payload.requirements
        revision_mode = _effective_revision_mode(payload.revision_mode, requirements)
        if revision_mode == "polish":
            from core.prose_polish import polish_requirements
            requirements = polish_requirements(requirements)
        if not requirements.strip():
            raise HTTPException(400, "请填写修订要求")
        model_cfg = llm(payload.model_name)
        settings = settings_for_chapter(load_project_settings(path), payload.number)
        title = source_file.splitlines()[0]

        def work(update, job_id):
            audit = PlanRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  payload.number, secrets=(model_cfg.get("api_key", ""),))
            update("已创建完整修订日志", {"log_path": str(audit.path)})
            baseline = {"kind": "candidate" if baseline_job else "saved_or_editor",
                        "job_id": baseline_job['id'] if baseline_job else None,
                        "chars": len(source)}
            if payload.work_object:
                baseline = {**payload.work_object, 'chars':len(source)}
            audit.write("revision_baseline", **baseline)
            update('修订基准：' + str(payload.work_object.get('title') or '') if payload.work_object
                   else "修订基准：上一份候选稿" if baseline_job else "修订基准：正文或编辑内容", baseline)
            update("已启用 LangGraph 修订流程", {"workflow_thread": job_id,
                   "model_name": payload.model_name, "chapter_number": payload.number})
            return run_revision_workflow(path, job_id, ContinuationLLM(model_cfg), update, audit,
                initial={"source": source, "title": title, "requirements": requirements,
                         "settings": settings, "chapter_number": payload.number,
                         "model_name": payload.model_name, "attempt": 0,
                         "revision_mode": revision_mode,
                         "original_source": original_source, "baseline": baseline})

        return jobs.start(path, "revise", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/revisions/{job_id}/resume", dependencies=[Depends(_write_required)])
    def resume_revision(project_id: str, job_id: str, payload: dict):
        from core.revision_workflow import read_revision_checkpoint, run_revision_workflow
        from core.continuation import ContinuationLLM
        from core.chapter_revision import chapter_body
        path = project_path(project_id)
        job = jobs.get(path, job_id)
        if not job or job.get("kind") != "revise" or job.get("status") not in ("failed", "interrupted", "cancelled"):
            raise HTTPException(400, "仅失败或中断的修订任务可恢复")
        thread_id = next((event.get("data", {}).get("workflow_thread") for event in job.get("events", [])
                          if event.get("data", {}).get("workflow_thread")), job_id)
        try:
            state = read_revision_checkpoint(path, thread_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if payload.get("model_name") != state["model_name"]:
            raise HTTPException(400, "请确认原修订任务使用的模型")
        _, chapter_file = existing_chapter(project_id, state["chapter_number"])
        current = chapter_file.read_text(encoding="utf-8")
        if chapter_body(current, current.splitlines()[0]) != state.get("original_source", state["source"]):
            raise HTTPException(409, "正文已变化或原任务使用了未保存的编辑内容，请重新生成建议稿")
        model_cfg = llm(state["model_name"])
        def work(update, new_job_id):
            audit = PlanRunLogger(path, new_job_id, model_cfg.get("model_name", ""),
                                  state["chapter_number"], secrets=(model_cfg.get("api_key", ""),))
            resume_mode = _effective_revision_mode(
                str(state.get("revision_mode") or "local"), str(state.get("requirements") or ""))
            promoted = resume_mode != state.get("revision_mode")
            workflow_thread = new_job_id if promoted else thread_id
            update("改动范围较大，已从局部补丁切换为整章修订" if promoted
                   else "从 LangGraph 检查点继续修订", {"workflow_thread": workflow_thread,
                   "model_name": state["model_name"], "chapter_number": state["chapter_number"],
                   "log_path": str(audit.path)})
            initial = ({**state, "revision_mode": resume_mode, "candidate": "",
                        "mechanical_issues": [], "issues": []} if promoted else None)
            return run_revision_workflow(path, workflow_thread, ContinuationLLM(model_cfg),
                                         update, audit, initial=initial)
        return jobs.start(path, "revise", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/revise/check", dependencies=[Depends(_write_required)])
    def check_revision(project_id: str, payload: ChapterRequest):
        from core.chapter_revision import check_chapter_candidate, chapter_body
        path, chapter_file = existing_chapter(project_id, payload.number)
        source_file = chapter_file.read_text(encoding="utf-8")
        title = source_file.splitlines()[0]
        source = chapter_body(payload.text or source_file, title)
        settings = settings_for_chapter(load_project_settings(path), payload.number)
        return {"issues": check_chapter_candidate(payload.preview.get("candidate", ""),
                                                   source, payload.requirements, settings)}

    @app.post("/api/projects/{project_id}/consistency", dependencies=[Depends(_write_required)])
    def consistency(project_id: str, payload: ChapterRequest):
        from core.consistency import check_consistency
        from core.plan_run_log import PlanRunLogger
        from core.continuation import read_chapter_summary, retrieve_context_for_beat
        from core.auto_wiki import wiki_context
        path, chapter_file = existing_chapter(project_id, payload.number)
        settings = load_project_settings(path)
        text = payload.text or chapter_file.read_text(encoding="utf-8")
        wiki = wiki_context(path, text, before_chapter=payload.number)
        previous_context = ""
        if payload.number > 1:
            previous_number = payload.number - 1
            previous_file = Path(chapter_path(path, previous_number))
            previous_text = previous_file.read_text(encoding="utf-8") if previous_file.is_file() else ""
            tail = previous_text[-3500:].strip()
            blocks = []
            # A character's latest durable state may have been established two
            # or three chapters earlier and omitted from the immediate previous
            # chapter.  Recent summaries are compact enough to carry together.
            for historical_number in range(max(1, payload.number - 3), payload.number):
                summary = read_chapter_summary(path, historical_number) or ""
                if summary:
                    blocks.append(f"【有效摘要·第{historical_number}章】\n" + summary)
            if tail:
                blocks.append(f"【章末原文·第{previous_number}章（紧邻本章）】\n" + tail)
            previous_context = "\n\n".join(blocks)
        if not payload.model_name:
            raise HTTPException(400, "故事审校需要选择大模型")
        model_cfg = llm(payload.model_name)
        embedding = get_embedding_config(cfg())

        def work(update, job_id):
            audit = PlanRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  payload.number, secrets=(model_cfg.get("api_key", ""),))
            update("已创建完整审校日志", {"log_path": str(audit.path)})
            update("正在整理上一章与补充证据")
            # Use both ends: chapter endings often switch to another character
            # line whose historical state is absent from the opening scene.
            audit_query = (text[:900] + "\n" + text[-900:]).strip()
            retrieved = retrieve_context_for_beat(
                path, embedding, audit_query, int(embedding.get("retrieval_k", 4) or 4),
                glossary=settings.get("glossary") or {}, source_query=audit_query,
                corpus_is_english=bool(settings.get("corpus_is_english")),
                glossary_hard_terms=settings.get("glossary_hard_terms") or [])
            update("正在进行故事审校：主线逻辑与可选情节增强")
            result = check_consistency(
                        text, settings, retrieved, model_cfg,
                        previous_context=previous_context, wiki_history=wiki,
                        progress=update, audit=audit, structured=True,
                        project_dir=path, chapter_number=payload.number,
                        previous_chapter_number=payload.number-1 if payload.number>1 else None)
            return {"chapter_number": payload.number, **result,
                    "log_path": str(audit.path),
                    "retrieved_chars": len(retrieved),
                    "previous_context_chars": len(previous_context),
                    "wiki_chars": len(wiki)}

        return jobs.start(path, "consistency", work, pass_job_id=True)

    @app.get("/api/projects/{project_id}/chapters/{number}/illustration")
    def get_chapter_illustration(project_id: str, number: int):
        import base64
        from core.chapter_illustration import illustration_path, validate_illustration_svg
        from core.chapter_export import render_svg_png
        target = illustration_path(project_path(project_id), number)
        if not target.is_file():
            return {"exists": False, "svg": ""}
        svg = validate_illustration_svg(target.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as directory:
            png = Path(directory) / 'preview.png'
            render_svg_png(svg, str(png))
            preview = 'data:image/png;base64,' + base64.b64encode(png.read_bytes()).decode('ascii')
        return {"exists": True, "svg": svg, "png": preview}

    @app.post("/api/projects/{project_id}/chapters/{number}/illustration",
              dependencies=[Depends(_write_required)])
    def generate_illustration(project_id: str, number: int, payload: dict):
        from core.chapter_illustration import generate_chapter_illustration
        from core.continuation import ContinuationLLM
        path = project_path(project_id)
        if number < 1:
            raise HTTPException(400, "章号必须大于零")
        model_cfg = llm(str(payload.get("model_name") or ""))
        preview = payload.get("preview") if isinstance(payload.get("preview"), dict) else {}
        model_label = str(payload.get("model_name") or model_cfg.get("model_name") or "")

        def work(update):
            update(f"开始生成第 {number} 章插图", {"model": model_label})
            return generate_chapter_illustration(
                path, number, ContinuationLLM(model_cfg), preview=preview,
                progress=lambda message: update(message))

        return jobs.start(path, "illustration", work)

    @app.post("/api/projects/{project_id}/chapters/{number}/export",
              dependencies=[Depends(_write_required)])
    def export_word(project_id: str, number: int):
        from core.chapter_illustration import illustration_path
        from core.chapter_export import export_chapter_docx
        path, chapter_file = existing_chapter(project_id, number)
        text = chapter_file.read_text(encoding="utf-8")
        title, _, body = text.partition("\n")
        target = Path(path) / "exports" / f"chapter_{number}.docx"
        image = illustration_path(path, number)
        svg = image.read_text(encoding="utf-8") if image.is_file() else None
        return export_chapter_docx(title, body, str(target), chapter_number=number,
                                   illustration_svg=svg)

    @app.get("/api/projects/{project_id}/chapters/{number}/export")
    def download_word(project_id: str, number: int):
        path = project_path(project_id)
        target = Path(path) / "exports" / f"chapter_{number}.docx"
        if not target.is_file():
            raise HTTPException(404, "请先生成 Word 文件")
        return FileResponse(target, filename=target.name)

    @app.post("/api/projects/{project_id}/exports/chapters",
              dependencies=[Depends(_write_required)])
    def export_selected_chapters(project_id: str, payload: ChapterExportRequest):
        from core.chapter_export import export_chapters_docx
        from core.chapter_illustration import illustration_path
        path = project_path(project_id)
        numbers = sorted(set(payload.numbers))
        if not numbers or any(number < 1 for number in numbers):
            raise HTTPException(400, "请至少选择一个有效章节")
        selected = []
        for number in numbers:
            _, chapter_file = existing_chapter(project_id, number)
            text = chapter_file.read_text(encoding="utf-8")
            title, _, body = text.partition("\n")
            image = illustration_path(path, number)
            selected.append({"number": number, "title": title, "body": body,
                             "illustration_svg": image.read_text(encoding="utf-8")
                             if image.is_file() else None})
        target = Path(path) / "exports" / "selected_chapters.docx"
        return export_chapters_docx(selected, str(target))

    @app.get("/api/projects/{project_id}/exports/chapters")
    def download_selected_chapters(project_id: str):
        target = Path(project_path(project_id)) / "exports" / "selected_chapters.docx"
        if not target.is_file():
            raise HTTPException(404, "请先生成多章 Word 文件")
        return FileResponse(target, filename=target.name)

    @app.get("/api/projects/{project_id}/jobs")
    def list_jobs(project_id: str):
        return jobs.list(project_path(project_id))

    @app.post("/api/projects/{project_id}/jobs/{job_id}/cancel", dependencies=[Depends(_write_required)])
    def cancel_job(project_id: str, job_id: str):
        path = project_path(project_id)
        if not jobs.get(path, job_id): raise HTTPException(404, '任务不存在')
        try: return jobs.cancel(path, job_id)
        except ValueError as exc: raise HTTPException(409,str(exc))

    @app.get("/api/projects/{project_id}/jobs/{job_id}")
    def get_job(project_id: str, job_id: str):
        job = jobs.get(project_path(project_id), job_id)
        if not job:
            raise HTTPException(404, "任务不存在")
        return job

    @app.get("/api/projects/{project_id}/logs/latest")
    def latest_generation_log(project_id: str):
        from core.run_log import latest_run_log
        path = latest_run_log(project_path(project_id))
        if not path:
            return {"path": "", "events": []}
        events = []
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return {"path": path, "events": events}

    @app.get("/api/projects/{project_id}/logs")
    def list_generation_logs(project_id: str):
        directory = Path(project_path(project_id)) / "runs"
        records = []
        for path in directory.glob("chapter_*.jsonl"):
            try:
                with path.open("r", encoding="utf-8") as stream:
                    first = json.loads(stream.readline())
                    events_count = 1 + sum(1 for _ in stream)
                if not isinstance(first, dict):
                    continue
                records.append({"id": path.stem, "chapter": first.get("chapter_number"),
                                "title": first.get("chapter_title") or "",
                                "created_at": first.get("timestamp") or "",
                                "events_count": events_count})
            except (OSError, json.JSONDecodeError):
                continue
        records.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True)
        return records

    @app.get("/api/projects/{project_id}/logs/{log_id}")
    def generation_log(project_id: str, log_id: str):
        if not log_id.startswith("chapter_") or not all(
                char.isalnum() or char in "_-" for char in log_id):
            raise HTTPException(404, "日志不存在")
        path = Path(project_path(project_id)) / "runs" / f"{log_id}.jsonl"
        if not path.is_file():
            raise HTTPException(404, "日志不存在")
        events = []
        with path.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        events.append(item)
                except json.JSONDecodeError:
                    continue
        return {"id": log_id, "events": events}

    @app.get("/api/projects/{project_id}/wiki")
    def wiki_index(project_id: str, query: str = ""):
        from core.auto_wiki import list_wiki_subjects
        return list_wiki_subjects(project_path(project_id), query)

    @app.get("/api/projects/{project_id}/wiki/relationships")
    def wiki_relationships(project_id: str, start_chapter: int | None = None,
                            end_chapter: int | None = None, view: str = "history"):
        from core.auto_wiki import _entity_aliases, wiki_relationship_graph
        if start_chapter is not None and start_chapter < 1:
            raise HTTPException(400, "起始章必须大于零")
        if end_chapter is not None and end_chapter < 1:
            raise HTTPException(400, "结束章必须大于零")
        if start_chapter and end_chapter and start_chapter > end_chapter:
            raise HTTPException(400, "章节范围无效")
        if view == "merged":
            from core.story_state import merged_relationship_graph
            result = merged_relationship_graph(project_path(project_id), end_chapter + 1 if end_chapter else None)
        else:
            result = wiki_relationship_graph(project_path(project_id), start_chapter, end_chapter)
        _, canonical_aliases = _entity_aliases(project_path(project_id))
        for alias, canonical in result.pop("name_aliases", {}).items():
            canonical_aliases.setdefault(canonical, set()).add(alias)
        result["aliases"] = {canonical: sorted(values) for canonical, values in canonical_aliases.items()}
        return result

    @app.post("/api/projects/{project_id}/wiki/relationships/candidates/{index}/confirm", dependencies=[Depends(_write_required)])
    def confirm_wiki_relationship(project_id: str, index: int):
        from core.story_state import confirm_relationship_candidate
        try:
            return confirm_relationship_candidate(project_path(project_id), index)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.get("/api/projects/{project_id}/wiki/identities")
    def wiki_identity_status(project_id: str):
        from core.wiki_identity import identity_status
        return identity_status(project_path(project_id))

    @app.post("/api/projects/{project_id}/wiki/identities/review", dependencies=[Depends(_write_required)])
    def review_wiki_identities(project_id: str, payload: dict):
        from core.continuation import ContinuationLLM
        from core.wiki_identity import review_identities
        path = project_path(project_id)
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            return review_identities(path, ContinuationLLM(model_cfg),
                                     progress=lambda message: update(message))
        return jobs.start(path, "wiki_identity", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/wiki/identities/decide", dependencies=[Depends(_write_required)])
    def decide_wiki_identity(project_id: str, payload: dict):
        from core.wiki_identity import decide_identity
        try:
            return decide_identity(project_path(project_id), str(payload.get("left") or ""),
                                   str(payload.get("right") or ""), str(payload.get("status") or ""))
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/api/projects/{project_id}/wiki/relationships/review-person", dependencies=[Depends(_write_required)])
    def review_person_relationships(project_id: str, payload: dict):
        from core.continuation import ContinuationLLM
        from core.wiki_relation_resolution import review_character_relationships
        path = project_path(project_id)
        subject = str(payload.get("subject") or "").strip()
        if not subject:
            raise HTTPException(400, "请先选择人物")
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            return review_character_relationships(path, subject, ContinuationLLM(model_cfg),
                                                  progress=lambda message: update(message),
                                                  through_chapter=int(payload.get("through_chapter") or 0) or None)
        return jobs.start(path, "wiki_relationship_review", work, pass_job_id=True)

    @app.get("/api/projects/{project_id}/wiki/subjects/{subject}")
    def wiki_subject(project_id: str, subject: str, before_chapter: int | None = None):
        from core.auto_wiki import wiki_entity_page
        if before_chapter is not None and before_chapter < 1:
            raise HTTPException(400, "章号必须大于零")
        return wiki_entity_page(project_path(project_id), subject, before_chapter)

    @app.get("/api/projects/{project_id}/wiki/subjects/{subject}/profile")
    def wiki_subject_profile(project_id: str, subject: str, before_chapter: int | None = None):
        from core.wiki_profiles import read_profile
        if before_chapter is not None and before_chapter < 1:
            raise HTTPException(400, "章号必须大于零")
        return {"profile": read_profile(project_path(project_id), subject, before_chapter)}

    @app.post("/api/projects/{project_id}/wiki/subjects/{subject}/profile",
              dependencies=[Depends(_write_required)])
    def generate_wiki_subject_profile(project_id: str, subject: str, payload: dict):
        from core.auto_wiki import wiki_entity_page
        from core.continuation import ContinuationLLM
        from core.wiki_profiles import (expand_uncertain_profile, generate_profile,
                                        read_profile, verify_profile)
        from core.wiki_run_log import WikiRunLogger
        path = project_path(project_id)
        before = payload.get("before_chapter")
        before = int(before) if before is not None else None
        if before is not None and before < 1:
            raise HTTPException(400, "章号必须大于零")
        if not wiki_entity_page(path, subject, before)["facts_count"]:
            raise HTTPException(400, "该人物尚无可用的 Wiki 事实")
        if payload.get("verify_only") and not read_profile(path, subject, before):
            raise HTTPException(400, "人物档案不存在或已过期，请先生成档案")
        if payload.get("expand_only") and not read_profile(path, subject, before):
            raise HTTPException(400, "人物档案不存在或已过期，请先生成档案")
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            audit = WikiRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  secrets=(model_cfg.get("api_key", ""),))
            update("开始编纂人物档案", {"subject": subject, "before_chapter": before})
            audit.write("profile_started", subject=subject, before_chapter=before)
            try:
                model = ContinuationLLM(model_cfg)
                if payload.get("expand_only"):
                    result = expand_uncertain_profile(
                        path, subject, model, before,
                        progress=lambda message: update(message), audit=audit)
                else:
                    if not payload.get("verify_only"):
                        generate_profile(path, subject, model, before,
                                         progress=lambda message: update(message),
                                         force=bool(payload.get("force")), audit=audit)
                    result = verify_profile(path, subject, model, before,
                                            progress=lambda message: update(message), audit=audit)
                audit.write("profile_completed", subject=subject, claims=len(result["claims"]),
                            evidence_count=result["evidence_count"],
                            verification_counts=result["verification_counts"])
                return {"subject": subject, "claims": len(result["claims"]),
                        "evidence_count": result["evidence_count"],
                        "verification_counts": result["verification_counts"]}
            except Exception as exc:
                audit.write("profile_failed", subject=subject,
                            error_type=type(exc).__name__, error=str(exc))
                raise
        return jobs.start(path, "wiki", work, pass_job_id=True)

    @app.get("/api/projects/{project_id}/wiki/pending")
    def wiki_pending(project_id: str):
        from core.auto_wiki import wiki_pending_chapters
        pending = wiki_pending_chapters(project_path(project_id))
        return {"pending": pending, "count": len(pending)}

    @app.get("/api/projects/{project_id}/wiki/review")
    def wiki_review_state(project_id: str):
        from core.wiki_review import review_status
        return review_status(project_path(project_id))

    @app.post("/api/projects/{project_id}/wiki/review", dependencies=[Depends(_write_required)])
    def review_wiki_route(project_id: str, payload: dict):
        from core.continuation import ContinuationLLM
        from core.wiki_review import review_high_risk_facts, review_status
        from core.wiki_run_log import WikiRunLogger
        path = project_path(project_id)
        state = review_status(path)
        if not state["counts"]["pending"] and not payload.get("force"):
            raise HTTPException(400, "没有待复核的高风险事实")
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            audit = WikiRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  secrets=(model_cfg.get("api_key", ""),))
            update("开始局部证据复核", {"pending": state["counts"]["pending"],
                                      "model": model_cfg.get("model_name", "")})
            try:
                result = review_high_risk_facts(
                    path, ContinuationLLM(model_cfg),
                    progress=lambda message, data=None: update(message, data), audit=audit,
                    only_pending=not bool(payload.get("force")))
                audit.write("review_completed", **result)
                return {**result, "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("review_run_failed", error_type=type(exc).__name__, error=str(exc))
                raise
        return jobs.start(path, "wiki", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/wiki/pending", dependencies=[Depends(_write_required)])
    def build_pending_wiki_route(project_id: str, payload: dict):
        from core.auto_wiki import build_pending_wiki, wiki_pending_chapters
        from core.continuation import ContinuationLLM
        from core.wiki_run_log import WikiRunLogger
        path = project_path(project_id)
        start_raw = payload.get("start")
        end_raw = payload.get("end")
        start = int(start_raw) if start_raw is not None else None
        end = int(end_raw) if end_raw is not None else None
        force = bool(payload.get("force"))
        if start is not None and start < 1:
            raise HTTPException(400, "起始章必须大于零")
        if end is not None and end < 1:
            raise HTTPException(400, "结束章必须大于零")
        if start is not None and end is not None and end < start:
            raise HTTPException(400, "章号范围无效")
        pending = [item for item in wiki_pending_chapters(path)
                   if (start is None or item["chapter"] >= start)
                   and (end is None or item["chapter"] <= end)]
        if not force and not pending and (start is None or end is None):
            message = "所选范围内没有待处理章节" if start is not None or end is not None else "Wiki 已是最新，无待处理章节"
            raise HTTPException(400, message)
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            audit = WikiRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  secrets=(model_cfg.get("api_key", ""),))
            update("已创建完整 Wiki 日志", {"log_path": str(audit.path)})
            try:
                result = build_pending_wiki(path, ContinuationLLM(model_cfg),
                                            progress=lambda message, data=None: update(message, data), audit=audit,
                                            start=start, end=end, force=force)
                audit.write("run_completed", **result)
                return {**result, "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("run_failed", error_type=type(exc).__name__, error=str(exc))
                raise
        return jobs.start(path, "wiki", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/wiki/relationships/rebuild", dependencies=[Depends(_write_required)])
    def rebuild_wiki_relationships(project_id: str, payload: dict):
        from core.auto_wiki import curate_relationships
        from core.continuation import ContinuationLLM
        path = project_path(project_id)
        start, end = int(payload.get("start") or 1), int(payload.get("end") or 0)
        if start < 1 or end < start:
            raise HTTPException(400, "章号范围无效")
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            result = curate_relationships(path, ContinuationLLM(model_cfg),
                                          progress=lambda message, data=None: update(message, data),
                                          start=start, end=end, force=True)
            return result
        return jobs.start(path, "wiki", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/wiki/chapters/{number}/retry", dependencies=[Depends(_write_required)])
    def retry_sensitive_wiki_chapter(project_id: str, number: int, payload: dict):
        """用用户指定的替代模型，单独重试被服务端内容策略拦截的章节。"""
        from core.auto_wiki import extract_chapter_facts, wiki_pending_chapters
        from core.continuation import ContinuationLLM
        from core.wiki_run_log import WikiRunLogger
        path = project_path(project_id)
        if number < 1 or not any(item["chapter"] == number and item["reason"] == "sensitive"
                                 for item in wiki_pending_chapters(path)):
            raise HTTPException(400, "该章当前不处于“内容受限”待处理状态")
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            audit = WikiRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  secrets=(model_cfg.get("api_key", ""),))
            update(f"正用替代模型处理第 {number} 章", {"log_path": str(audit.path)})
            try:
                result = extract_chapter_facts(path, number, ContinuationLLM(model_cfg),
                                               progress=lambda message, data=None: update(message, data), audit=audit)
                audit.write("retry_completed", chapter=number, status=result.get("status"),
                            facts=len(result.get("facts", [])))
                return {"chapter": number, "facts": len(result.get("facts", [])),
                        "status": result.get("status"), "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("retry_failed", chapter=number,
                            error_type=type(exc).__name__, error=str(exc))
                raise
        return jobs.start(path, "wiki", work, pass_job_id=True)

    @app.post("/api/projects/{project_id}/wiki", dependencies=[Depends(_write_required)])
    def build_wiki_route(project_id: str, payload: dict):
        from core.auto_wiki import build_wiki
        from core.continuation import ContinuationLLM
        from core.wiki_run_log import WikiRunLogger
        path = project_path(project_id)
        start = int(payload.get("start") or 1)
        end = int(payload.get("end") or start)
        if start < 1 or end < start:
            raise HTTPException(400, "章号范围无效")
        model_cfg = llm(str(payload.get("model_name") or ""))
        def work(update, job_id):
            audit = WikiRunLogger(path, job_id, model_cfg.get("model_name", ""),
                                  secrets=(model_cfg.get("api_key", ""),))
            update("已创建完整 Wiki 日志", {"log_path": str(audit.path)})
            try:
                result = build_wiki(path, ContinuationLLM(model_cfg), start, end,
                                    progress=lambda message, data=None: update(message, data), audit=audit)
                audit.write("run_completed", **result)
                return {**result, "log_path": str(audit.path)}
            except Exception as exc:
                audit.write("run_failed", error_type=type(exc).__name__, error=str(exc))
                raise
        return jobs.start(path, "wiki", work, pass_job_id=True)

    @app.get("/api/projects/{project_id}/wiki/logs/{job_id}")
    def wiki_full_log(project_id: str, job_id: str):
        from core.wiki_run_log import read_wiki_run_log
        path = project_path(project_id)
        job = jobs.get(path, job_id)
        if not job or job.get("kind") != "wiki":
            raise HTTPException(404, "Wiki 任务不存在")
        try:
            return {"id": job_id, "entries": read_wiki_run_log(path, job_id)}
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "此任务没有完整日志") from None

    from web.chat import register_chat
    def chat_request(data):
        preview = dict(data.get('plan_baseline_preview', {})) if data['tool'] == 'plan_revision' else {}
        if data.get('target_beat_count') is not None:
            preview['_target_beat_count'] = data['target_beat_count']
        return ChapterRequest(number=data['chapter'], model_name=data['model_name'],
                              preview=preview,
                              plan_baseline=data.get('plan_baseline', {}),
                              work_object=data.get('work_object', {}),
                              revision_source=data.get('revision_source'),
                              requirements=data.get('requirements', ''),
                              plan_revision_scope=data.get('revision_scope', 'local'))
    def chat_illustration(project,data):
        settings = settings_for_chapter(load_project_settings(project_path(project)),data['chapter'])
        notes = str(settings.get('illustration_style_notes') or '')
        requirements = str(data.get('requirements') or '').strip()
        preview = {'illustration_style_notes':(notes+'\n'+requirements).strip()} if requirements else {}
        return generate_illustration(project,data['chapter'],{'model_name':data['model_name'],'preview':preview})
    def chat_blueprint(project,data):
        return generate_story_blueprint(project, BlueprintGenerateRequest(
            model_name=data['model_name'], requirements=data.get('requirements', ''),
            mode=data.get('blueprint_mode', 'create')))
    register_chat(app, workspace_root, project_path, llm, {
        'plan': lambda project, data: suggest_plan(project, chat_request(data)),
        'plan_revision': lambda project, data: revise_plan(project, chat_request(data)),
        'generate': lambda project, data: generate(project, GenerateRequest(
            number=data['chapter'], model_name=data['model_name'],
            overwrite=data.get('generation_mode') == 'regenerate',
            regenerate_from_scratch=data.get('generation_mode') == 'regenerate',
            requirements=(data.get('original_user_request', '')
                          if data.get('generation_mode') == 'regenerate'
                          else data.get('requirements', '')))),
        'consistency': lambda project, data: consistency(project, chat_request(data)),
        'revise': lambda project, data: revise(project, chat_request(data)),
        'illustration': chat_illustration,
        'blueprint': chat_blueprint,
    }, jobs, _write_required, resume_tools={
        'plan': lambda project, job_id, data: resume_plan(project,job_id,{'model_name':data['model_name']}),
        'revise': lambda project, job_id, data: resume_revision(project,job_id,{'model_name':data['model_name']}),
    })
