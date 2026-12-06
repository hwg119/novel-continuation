# core/continuation.py
# -*- coding: utf-8 -*-
"""续写引擎：按“分幕”逐段生成一章，边生成边落盘。

小参数量本地模型（7B/8B）一次写整章容易陷入复读循环，因此把一章拆成若干
“幕”，每幕一次独立的 LLM 调用，并配合：

* 只带上一幕末尾 260 字作为衔接上下文（而非整章，避免回声复读）
* 禁写清单：把已写段落的开头列进提示词，明确禁止雷同
* 段落级 + 句子级去重
* Ollama 走原生 /api/chat，可传 repeat_penalty / think=false

每写完一幕就落盘一次，中断最多丢一幕。
"""
import json
import os
import re
import time
import urllib.request
from collections.abc import Callable

from core.project_manager import chapter_path, chapters_dir, list_chapter_files
from core.utils import read_file
from core.plan_inputs import planning_input_prompt, planning_inputs, current_creation_request
from core.observability import observe


# ----------------------------- LLM 调用 -----------------------------

class ContinuationLLM:
    """续写统一调用入口：Ollama 走原生接口，其余走 llm_adapters。"""

    def __init__(self, llm_config: dict):
        self.cfg = dict(llm_config or {})
        self.fmt = str(self.cfg.get("interface_format", "")).strip().lower()
        self.is_ollama = self.fmt == "ollama"
        self.last_response_diagnostics = {}

    @observe('llm.complete', kind='LLM')
    def complete(self, prompt: str, system: str = "",
                 temperature: float = None, num_predict: int = None,
                 disable_thinking: bool = False, thinking_effort: str = None,
                 on_chunk=None) -> str:
        temperature = (self.cfg.get("temperature", 0.8)
                       if temperature is None else temperature)
        self.last_response_diagnostics = {"model_name": self.cfg.get("model_name"),
                                          "interface_format": self.cfg.get("interface_format"),
                                          "requested_max_tokens": int(num_predict or self.cfg.get("max_tokens", 4096))}
        if self.is_ollama:
            return self._ollama_chat(prompt, system, temperature, num_predict, on_chunk)
        return self._adapter_invoke(prompt, system, temperature, num_predict,
                                    disable_thinking=disable_thinking, thinking_effort=thinking_effort,
                                    on_chunk=on_chunk)

    # -- 原生 Ollama --------------------------------------------------

    def _ollama_root(self) -> str:
        url = str(self.cfg.get("base_url", "") or "http://localhost:11434").rstrip("/")
        for suffix in ("/v1", "/api"):
            if url.endswith(suffix):
                url = url[: -len(suffix)]
        return url

    def _ollama_chat(self, prompt, system, temperature, num_predict, on_chunk=None) -> str:
        payload = {
            "model": self.cfg.get("model_name", ""),
            "messages": [
                {"role": "system", "content": system or ""},
                {"role": "user", "content": prompt},
            ],
            "stream": on_chunk is not None,
            "think": False,
            "options": {
                "temperature": temperature,
                "top_p": 0.9,
                "repeat_penalty": 1.15,
                "repeat_last_n": 1024,
                "num_predict": int(num_predict or self.cfg.get("max_tokens", 4096)),
                "num_ctx": int(self.cfg.get("num_ctx", 8192) or 8192),
            },
        }
        req = urllib.request.Request(
            self._ollama_root() + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        timeout = int(self.cfg.get("timeout", 2400) or 2400)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if on_chunk is not None:
                parts = []
                for line in resp:
                    data = json.loads(line)
                    if data.get('error'): raise ValueError(data['error'])
                    content = (data.get('message') or {}).get('content') or ''
                    if content:
                        parts.append(content)
                        on_chunk(content)
                return ''.join(parts)
            data = json.loads(resp.read().decode("utf-8"))
        self.last_response_diagnostics.update({key: data.get(key) for key in
            ("done_reason", "prompt_eval_count", "eval_count", "total_duration")})
        return (data.get("message") or {}).get("content", "") or ""

    # -- 通用适配器 ----------------------------------------------------

    def _adapter_invoke(self, prompt, system, temperature, num_predict,
                        disable_thinking=False, thinking_effort=None, on_chunk=None) -> str:
        from llm_adapters import create_llm_adapter
        model_name = str(self.cfg.get("model_name", "")).lower()
        extra_body = None
        if thinking_effort is not None:
            if disable_thinking:
                raise ValueError("不能同时关闭思考并指定思考强度")
            if thinking_effort != "low" or model_name != "deepseek-flash" or self.fmt not in {"openai", "deepseek"}:
                raise ValueError("当前显式思考策略仅支持 DeepSeek flash 的 low 模式")
            extra_body = {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}
        if disable_thinking and self.fmt in {"openai", "deepseek"}:
            if self.fmt == "deepseek" or model_name == "deepseek-flash":
                extra_body = {"thinking": {"type": "disabled"}}
            elif model_name == "minimax-m3" or model_name.startswith("mimo-v2.6-"):
                extra_body = {"thinking": {"type": "disabled"}}
            elif model_name.startswith(("qwen3.5-", "qwen3.6-", "qwen3.7-",
                                        "qwen3.8-", "deepseek-v4")):
                # 百炼 OpenAI 兼容接口要求此参数位于请求体顶层。
                extra_body = {"enable_thinking": False}
            elif model_name.startswith("glm-5.3"):
                # GLM 5.3 不能关闭思考；low 是结构化任务最接近关闭的模式。
                extra_body = {"reasoning_effort": "low"}
        adapter = create_llm_adapter(
            interface_format=self.cfg.get("interface_format", "OpenAI"),
            base_url=self.cfg.get("base_url", ""),
            model_name=self.cfg.get("model_name", ""),
            api_key=self.cfg.get("api_key", ""),
            temperature=temperature,
            max_tokens=int(num_predict or self.cfg.get("max_tokens", 4096)),
            timeout=int(self.cfg.get("timeout", 600) or 600),
            extra_body=extra_body,
        )
        full_prompt = f"{system}\n\n{prompt}" if system else prompt
        client = getattr(adapter, '_client', None)
        if on_chunk is not None and callable(getattr(client, 'stream', None)):
            parts = []
            for chunk in client.stream(full_prompt):
                content = chunk.content
                if isinstance(content, list):
                    content = ''.join(item.get('text', '') for item in content
                                      if isinstance(item, dict) and item.get('type') == 'text')
                if content:
                    parts.append(content)
                    on_chunk(content)
            return ''.join(parts)
        result = adapter.invoke(full_prompt) or ""
        if on_chunk is not None and result:
            on_chunk(result)  # Non-streaming providers return one complete response.
        self.last_response_diagnostics.update(getattr(adapter, "last_response_diagnostics", {}))
        self.last_response_diagnostics["requested_thinking_parameters"] = extra_body
        return result


# ----------------------------- 文本处理 -----------------------------

def read_style_sample(project_dir: str, settings: dict) -> str:
    """取一段语体样本。

    母本是英文时，读英文段落却要求「模仿语体写中文」是跨语言的；此时可用
    配置里的自定义中文语体锚（``style_sample.custom_text``），优先级高于母本章节。
    """
    sample = settings.get("style_sample") or {}
    length = int(sample.get("length") or 450)

    custom = (sample.get("custom_text") or "").strip()
    if custom:
        return custom[:length].strip()

    chapter = int(sample.get("chapter") or 0)
    start = int(sample.get("start") or 0)

    files = list_chapter_files(project_dir)
    if not files:
        return ""

    if chapter:
        path = chapter_path(project_dir, chapter)
        if not os.path.exists(path):
            path = files[-1][2]
    else:
        path = files[-1][2]

    text = read_file(path)
    if not text:
        return ""
    if start >= len(text):
        start = max(0, len(text) // 3)
    return text[start:start + length].strip()


def clean_text(text: str, settings: dict = None) -> str:
    """去掉思维链和 Markdown 外壳，保留正文中的字母、名称与代号。"""
    settings = settings or {}
    text = re.sub(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|$)", "",
                  text or "", flags=re.DOTALL)
    text = re.sub(r"(?m)^[ \t]*```[A-Za-z0-9_-]*[ \t]*(?:\r?\n|$)", "", text)
    text = text.replace("```", "").strip()

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines and re.match(r"^第\s*[0-9一二三四五六七八九十百千○零〇两]+\s*[回章节]", lines[0].strip()):
        lines = lines[1:]
    text = "\n".join(lines)

    # 字母可能是姓名首字母、线索代号或正文语言，不能按字符集删除。
    text = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+", "", text)
    text = text.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")
    text = re.sub(r"(?<!\w)[*_]([^*_\n]+)[*_](?!\w)", r"\1", text)

    if settings.get("traditional"):
        try:
            import zhconv
            text = zhconv.convert(text, "zh-hant").replace("裡", "裏")
        except Exception:
            pass

    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"^[ \t　]+", "", text, flags=re.MULTILINE)
    return text.strip()


def paragraphs(text: str) -> list:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def dedupe(paras: list) -> tuple:
    """段落级 + 句子级去重，返回 (保留段落, 丢弃数量)。"""
    seen_head = set()
    seen_sent = set()
    seen_dialogue = set()
    out = []
    dropped = 0
    for p in paras:
        flat = re.sub(r"\s+", "", p)
        head = flat[:16]
        if head and head in seen_head:
            dropped += 1
            continue
        dialogue = [re.sub(r"\s+", "", item) for item in
                    re.findall(r'[“\"]([^”\"]{8,})[”\"]', flat)]
        if any(item in seen_dialogue for item in dialogue):
            dropped += 1
            continue
        kept = []
        for s in re.split(r"(?<=[。！？])", p):
            s2 = re.sub(r"\s+", "", s)
            if len(s2) >= 8:
                if s2 in seen_sent:
                    dropped += 1
                    continue
                seen_sent.add(s2)
            if s2:
                kept.append(s)
        seen_dialogue.update(dialogue)
        body = "".join(kept).strip()
        if not body:
            continue
        seen_head.add(head)
        out.append(body)
    return out, dropped


def _planned_locations(description: str) -> list[str]:
    """从结构化分幕描述的“地点/场景”字段提取校验锚点。"""
    matches = re.findall(r"(?:地点|场景)\s*[:：]\s*([^】\n；。]+)", description or "")
    locations = []
    for value in matches:
        for item in re.split(r"[、,/，]|(?:\s+(?:与|和|及)\s+)", value):
            item = item.strip(" ｜|：:，,；;。")
            if len(item) >= 2:
                locations.append(item)
    return list(dict.fromkeys(locations))


def validate_beat_output(paras: list, beat: dict, next_beat: dict | None = None) -> list[str]:
    """生成后做轻量质量检查；只告警、记录，不擅自改写正文。"""
    text = "\n".join(paras)
    if not text.strip():
        return ["本幕正文为空，需要重新生成"]
    desc = str(beat.get("desc", "") or "")
    expected = _planned_locations(desc)
    warnings = [f"本幕预期地点未出现：{term}" for term in expected if term not in text]
    if next_beat:
        next_desc = str(next_beat.get("desc", "") or "")
        for term in _planned_locations(next_desc):
            if term not in expected and term in text:
                warnings.append(f"疑似提前进入下一幕地点：{term}")
    return warnings


def forbidden_list(paras: list) -> str:
    items = [re.sub(r"\s+", "", p)[:14] for p in paras[-14:]]
    return "\n".join(f"  - {it}…" for it in items) if items else "  (暂无)"


def _model_review_and_revise_beat(llm, draft: str, beat: dict, previous_tail: str = "",
                                  system: str = "", temperature: float = 0.35,
                                  num_predict: int = 4096, run_log=None,
                                  beat_index: int | None = None) -> str:
    """用同一模型完成审稿和必要的最小修订。"""
    review_prompt = f"""你现在是小说连续性审稿人。

【上一段结尾】
{previous_tail[-1800:]}

【当前场景说明】
{str(beat.get('desc') or '')[:3000]}

【候选正文】
{draft}

只检查会影响读者理解的明确问题：地点转换是否缺少必要动机，时间先后是否无法成立，
人物是否使用了尚未获得的信息。普通移动、省略等待、模糊时间、回忆、倒叙和文学性表达
都允许。无法确认时使用 uncertain，不要补造事实。只返回 JSON，不要 Markdown：
{{"status":"clear|needs_review|conflict","issues":[{{"type":"location|timeline|knowledge|transition","severity":"low|medium|high","judgment":"confirmed|uncertain","evidence":"原文短引","reason":"影响理解的原因","minimal_fix":"最小修订方向"}}]}}"""
    review_raw = llm.complete(review_prompt, system=system, temperature=temperature,
                              num_predict=min(num_predict, 1800), disable_thinking=True)
    review = None
    try:
        match = re.search(r"\{.*\}", review_raw or "", flags=re.DOTALL)
        review = json.loads(match.group(0)) if match else None
    except (TypeError, ValueError, json.JSONDecodeError):
        review = None
    if run_log:
        run_log.write("beat_continuity_review", beat_index=beat_index,
                      review=review_raw, parsed_review=review)
    issues = (review or {}).get("issues") if isinstance(review, dict) else []
    confirmed = [item for item in issues if isinstance(item, dict)
                 and item.get("judgment") == "confirmed"
                 and item.get("severity") in {"medium", "high"}]
    if not confirmed:
        return draft
    revise_prompt = f"""请修订下面的小说场景，解决审稿意见中 confirmed 的问题。
保留原有视角、语气、人物关系和想象空间。只做最小修改，优先通过动作、对话或自然过渡
完成修复，不新增精确日期、钟点、路线或解释性段落。只输出修订后的小说正文。

【审稿意见】
{json.dumps(confirmed, ensure_ascii=False)}

【原正文】
{draft}"""
    revised = llm.complete(revise_prompt, system=system, temperature=temperature,
                           num_predict=num_predict, disable_thinking=True)
    revised = clean_text(revised, {})
    if run_log:
        run_log.write("beat_continuity_revision", beat_index=beat_index,
                      issues=confirmed, revised_chars=len(revised))
    return revised or draft


# ----------------------------- 提示词 -----------------------------

def build_beat_prompt(beat: dict, all_beats: list, written_paras: list,
                      style: str, settings: dict, chars_per_beat: int,
                      retrieved_context: str = "",
                      previous_summaries: list = None,
                      previous_chapter_tail: str = "", audit=None) -> str:
    from core.agent_skill import skill_guidance
    guidance = skill_guidance("chapter-writing", audit=audit, stage=f"beat_{beat.get('num', '')}")
    num = beat.get("num", "")
    name = beat.get("name", "")
    desc = beat.get("desc", "")

    outline = "\n".join(
        f"{b.get('num', '')}、{b.get('name', '')}：{(b.get('desc', '') or '')[:40]}…"
        for b in all_beats
    )
    if written_paras:
        # 章内衔接保留上一幕末尾的完整自然段。早期 260 字适合小模型防复读，
        # 但容易丢失一幕内较早出现的道具、决定和人物状态；约 1000 字更稳妥。
        recent_paras = []
        recent_chars = 0
        for paragraph in reversed(written_paras):
            addition = len(paragraph) + (2 if recent_paras else 0)
            if recent_paras and recent_chars + addition > 1000:
                break
            recent_paras.append(paragraph)
            recent_chars += addition
            if recent_chars >= 1000:
                break
        tail = "\n\n".join(reversed(recent_paras))
    else:
        tail = "(本幕为全章开头)"

    # 前几章摘要：按章号倒序拼成一段，标清楚是第几章
    summaries_block = ""
    if previous_summaries:
        lines = [f"  - 第{n}章：{s}" for n, s in previous_summaries]
        summaries_block = "\n【前几章剧情摘要】（保证跨章剧情连贯，请勿复述或改写其内容）\n" + "\n".join(lines) + "\n"

    previous_tail_block = ""
    if not written_paras and previous_chapter_tail.strip():
        previous_tail_block = (
            "\n【上一章正文结尾】（第一幕必须直接承接；不得复述、改写或跳过其未完成动作）\n"
            + previous_chapter_tail.strip()[-2400:] + "\n"
        )

    wiki_block = ""
    wiki_history = str(settings.get("_wiki_history_context") or "").strip()
    if wiki_history:
        wiki_block = (
            "\n【Wiki 连续性证据包】（只用于核对事实，不是本幕必须复述的素材）\n"
            "优先级低于本章已写正文、上一章正文结尾和有效摘要。只采用与本幕人物、地点、"
            "物品或未解决线索直接相关的条目；不得为了用上 Wiki 而生硬提及旧事。\n"
            "state/近期状态只证明对应章节当时如此；event/已发生事件只能作为历史；"
            "relationship 可能变化；stable 才可在无冲突时视为持续设定。"
            "不同条目冲突时采用章节较新的记录。绝不可把‘当前是否未知’补写成确定事实。\n"
            + wiki_history[:2200] + "\n"
        )
    book_overview = str(settings.get("_book_overview") or "").strip()
    book_overview_block = (
        "\n【截至本章前的全书概述】（只用于长期方向，不作为具体地点和时间证据）\n"
        + book_overview[:6000] + "\n"
        if book_overview else ""
    )

    # 术语表：强制使用工程固定译名，避免译名漂移
    glossary_block = ""
    glossary = settings.get("glossary") or {}
    if isinstance(glossary, dict):
        items = []
        for zh, en in glossary.items():
            zh = str(zh or "").strip()
            if not zh:
                continue
            en = str(en or "").strip()
            items.append(f"  - {zh}（{en}）" if en else f"  - {zh}")
        if items:
            glossary_block = ("\n【术语表】（必须原样使用以下固定译名，不得改写、不得另造译名）\n"
                              + "\n".join(items) + "\n")

    is_last = all_beats and num == all_beats[-1].get("num")
    current_index = next((i for i, item in enumerate(all_beats) if item is beat), -1)
    next_beat = all_beats[current_index + 1] if 0 <= current_index < len(all_beats) - 1 else None
    next_beat_rule = ""
    if next_beat:
        next_beat_rule = (
            f"不得进入下一幕「{next_beat.get('name', '')}」的场景或展开其事件"
            f"（下一幕任务：{next_beat.get('desc', '')}）。"
        )
    closing = settings.get("closing_formula", "")
    if is_last and closing:
        end_rule = f"本幕为全章末幕：末句必须以「{closing}」作结。"
    elif is_last:
        end_rule = "本幕为全章末幕：写足收束气象，自然收尾。"
    else:
        end_rule = "本幕写完即止，不要总结全章，不要写结束语。"

    script_rule = "全文使用繁体字" if settings.get("traditional") else "全文使用简体字，须与母本一致"

    voices = settings.get("character_voices", "").strip()

    forbidden_words = settings.get("forbidden_words") or []
    forbid_line = ""
    if forbidden_words:
        forbid_line = "作者禁用词句：" + "、".join(forbidden_words) + "\n"

    extra = settings.get("extra_requirements", "").strip()
    extra_line = f"\n【附加要求】\n{extra}\n" if extra else ""

    retrieved_block = ""
    if retrieved_context and retrieved_context.strip():
        retrieved_block = (
            f"\n【母本相关片段】（较早的历史参考；只用于补充人物/设定/世界观细节，"
            f"不得直接抄写，也不得覆盖最近章节已经发生的变化）\n{retrieved_context.strip()[:1200]}\n"
        )

    return f"""{guidance}

【本书背景】
{settings.get('background', '') or '(未填写)'}

【本章回目】
{settings.get('chapter_title', '') or '(未填写)'}
【本章目标】
{settings.get('chapter_brief', '') or '(按分幕大纲推进)'}
{planning_input_prompt(settings)}
{glossary_block}
【上下文优先级】
本章任务与专属要求 > 已写正文末尾与最近章节摘要 > Wiki 历史依据 > 母本相关片段。
历史资料只说明过去曾经如此；若没有较晚原文确认，不得写成当前仍然成立。

【本章分幕大纲】（仅供掌握全局，已写部分切勿重述）
{outline}

【语体样本】（只学习句法、节奏和氛围，不照抄句子与情节；已有设定仍以实际上下文为准）
{style or '(未提供)'}{retrieved_block}

【已写正文的末尾】（须自然衔接，但不得复述其字句）
{tail}
{previous_tail_block}{summaries_block}{book_overview_block}{wiki_block}

【已写过的段落开头（禁写清单，严禁写出雷同句子）】
{forbidden_list(written_paras)}

【本幕任务】第{num}幕「{name}」：{desc}
【本幕状态卡】
{json.dumps({key: beat.get(key, '') for key in ('pov', 'time', 'location', 'known_before', 'new_facts', 'end_state')}, ensure_ascii=False)}

【本次交付要求】
- 本幕约 {chars_per_beat} 字。{end_rule}{next_beat_rule}
- {script_rule}；使用中文标点，直接输出自然段，无标题、Markdown 或说明。
- 人物口吻：{voices or '沿用上下文中的人物声音'}。
- 落实本幕事件与结束状态，可补充服务场景的动作、互动与细节，不凭空改变主线事实。
{forbid_line}{extra_line}"""



# ----------------------------- 生成主流程 -----------------------------

def retrieve_context_for_beat(project_dir: str, embedding_cfg: dict,
                              query: str, k: int, glossary: dict = None,
                              source_query: str = "",
                              corpus_is_english: bool = True,
                              glossary_hard_terms=None, return_details: bool = False,
                              before_chapter: int | None = None):
    """从工程向量库检索与 query 最相关的 k 段母本片段，返回拼接文本。

    失败时返回空字符串（续写流程可以容忍检索为空）。
    """
    if not query or not query.strip():
        return ("", {}) if return_details else ""
    try:
        from embedding_adapters import create_embedding_adapter
        from core.vectorstore import glossary_terms_for_query, hybrid_search
        adapter = create_embedding_adapter(
            embedding_cfg.get("interface_format", ""),
            embedding_cfg.get("api_key", ""),
            embedding_cfg.get("base_url", "") or "http://localhost:11434/api",
            embedding_cfg.get("model_name", ""),
        )
        required_terms, optional_terms = glossary_terms_for_query(
            query, glossary, source_query=source_query,
            corpus_is_english=corpus_is_english,
            hard_terms=glossary_hard_terms,
        )
        results = hybrid_search(
            adapter, query, project_dir, k=k,
            required_terms=required_terms,
            optional_terms=optional_terms,
        )
        if before_chapter is not None:
            results = [row for row in results
                       if row.get("chapter") is None or row["chapter"] < before_chapter]
        context = "\n".join(row["text"] for row in results)[:2000]
        details = {
            "query": query,
            "source_query": source_query,
            "required_terms": required_terms,
            "optional_terms": optional_terms,
            "results": [{
                key: row.get(key) for key in (
                    "id", "chapter", "seg_index", "score", "semantic_score",
                    "keyword_bm25", "constraint_mode", "matched_terms",
                )
            } | {"text_excerpt": (row.get("text") or "")[:180]} for row in results],
        }
        return (context, details) if return_details else context
    except Exception as e:
        logging = __import__("logging")
        logging.warning("续写检索母本失败：%s", e)
        return ("", {"error": str(e)}) if return_details else ""


# ----------------------------- 检索前翻译 -----------------------------

# 母本是英文原著时，中文 query 直接检索会有明显的跨语言语义损失
# （实测余弦相似度掉约 0.18）。先把 query 译成英文再检索可挽回约八成。
TRANSLATE_PROMPT = """把下面的中文检索意图翻译成英文，用于在英文原著语料中做语义检索。

要求：
1. 只输出一行英文译文，不要解释、不要引号、不要 markdown。
2. 人名、地名等专有名词使用该作品通行的英文或原文拼写；不确定时保持原词，不要臆造译名。
3. 保留关键名词、动作与场景，不要概括、不要扩写。

【中文】
{text}
"""


def translate_query_to_english(llm, text: str, max_chars: int = 300) -> str:
    """把中文检索 query 译成英文；失败返回空字符串，调用方回退用中文检索。"""
    if not text or not text.strip():
        return ""
    prompt = TRANSLATE_PROMPT.format(text=text.strip()[:800])
    try:
        raw = llm.complete(prompt, system="你是翻译，只输出英文译文。",
                           temperature=0.1, num_predict=max(64, max_chars))
        out = (raw or "").strip().strip("\"'`").strip()
        out = out.splitlines()[0].strip() if out else ""
        return out[:max_chars]
    except Exception as e:
        logging = __import__("logging")
        logging.warning("检索 query 翻译失败：%s", e)
        return ""


# ----------------------------- 摘要工具 -----------------------------

DEFAULT_SUMMARY_CHARS = 320


SUMMARY_PROMPT = """请把下面这章小说压缩为不超过 {max_chars} 字的中文剧情摘要。

要求：
1. 只写客观事件和结果，不写修饰语。
2. 保留人物姓名、关键地点、关键物品。
3. 必须覆盖章节开端、主要发展和章末状态；存在多条人物线时，每条推动后文的主要线索至少交代一次。
4. 优先保留改变后续剧情的信息：新发现、决定、冲突结果、未解决问题和人物最后所处状态。
5. 时态保持过去式，不评价、不总结。
6. 不输出 markdown、标题、引号，直接写摘要文本。
7. 不得猜测或补造未明确出现的咒语、人物状态、死亡、动机或事件原因；不确定则省略。

【正文（已按位置标出开端、发展与结尾；标签不是正文）】
{text}
"""


SUMMARY_REVIEW_PROMPT = """请对照正文检查候选摘要是否遗漏了推动后文的重要内容。

重点检查：章节中段的关键转折、并行人物线、章末新发现、决定、未解决问题和最终状态。
如果有遗漏，直接补齐并重写；如果没有遗漏，也重新输出候选摘要。最终文本不超过 {max_chars} 字，
只输出完整的中文剧情摘要，不输出分析、标题、Markdown 或说明，不得补造正文没有的事实。

【正文】
{text}

【候选摘要】
{summary}
"""


def _chapter_summary_path(project_dir: str, chapter_number: int) -> str:
    return os.path.join(chapters_dir(project_dir), f"chapter_summary_{chapter_number}.txt")


def _book_overview_path(project_dir: str) -> str:
    return os.path.join(chapters_dir(project_dir), "book_overview.txt")


def read_book_overview(project_dir: str) -> str:
    path = _book_overview_path(project_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def write_book_overview(project_dir: str, text: str) -> None:
    if not str(text or "").strip():
        return
    os.makedirs(chapters_dir(project_dir), exist_ok=True)
    with open(_book_overview_path(project_dir), "w", encoding="utf-8") as fh:
        fh.write(str(text).strip()[:12000] + "\n")


def update_book_overview(llm: "ContinuationLLM", old: str, recent_summaries: list,
                        chapter_number: int, max_chars: int = 6000) -> str:
    """从已有全书概述和章节摘要增量更新长期故事概述。"""
    prompt = f"""你是长篇小说的长期摘要编辑。
【旧版全书概述】
{old or '（尚未建立）'}
【最近完成章节摘要】
{json.dumps(recent_summaries[-8:], ensure_ascii=False)}
请更新截至第 {chapter_number} 章的全书概述。只保留正文明确支持的长期事实、故事线状态、
关键关系变化和未解决问题。新章节没有改变的内容保持原样，不要把临时地点、普通动作或推测
写成长期设定，不要提前安排未来剧情。控制在 {max_chars} 字以内，输出完整概述正文，不要标题说明。"""
    return (llm.complete(prompt, system="你只负责维护长期故事概述。",
                         temperature=0.2, num_predict=max_chars * 2,
                         disable_thinking=True) or "").strip()[:max_chars]


def write_chapter_summary(project_dir: str, chapter_number: int,
                          summary_text: str) -> None:
    """持久化单章摘要到 chapters/chapter_summary_N.txt。"""
    path = _chapter_summary_path(project_dir, chapter_number)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(summary_text.strip() + "\n")


def validate_chapter_summary(summary_text: str) -> list[str]:
    """检查摘要是否能安全作为后续规划上下文。"""
    text = str(summary_text or "").strip()
    if not text:
        return ["摘要为空"]
    issues = []
    if re.search(r"<think(?:ing)?>|</think(?:ing)?>", text, flags=re.IGNORECASE):
        issues.append("摘要包含模型思考内容")
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if chinese < 12 or latin > max(24, chinese):
        issues.append("摘要缺少有效中文剧情")
    if text[-1:] not in "。！？…’”）】":
        issues.append("摘要末句不完整")
    return issues


def _normalize_chapter_summary(raw: str, max_chars: int) -> str:
    """清除推理与格式，并只在完整句边界内截断。"""
    text = clean_text(raw or "")
    text = re.sub(r"^\s*(?:剧情)?摘要\s*[：:]\s*", "", text).strip()
    text = re.sub(r"\s+", "", text)
    if len(text) > max_chars:
        prefix = text[:max_chars]
        ends = [match.end() for match in re.finditer(r"[。！？…]+[’”）】]?", prefix)]
        text = prefix[:ends[-1]] if ends and ends[-1] >= max(20, max_chars // 2) else ""
    return text.strip()


def read_chapter_summary(project_dir: str, chapter_number: int) -> str:
    """读取有效的 chapter_summary_N.txt；损坏或不存在均返回 None。"""
    path = _chapter_summary_path(project_dir, chapter_number)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read().strip()
            return None if validate_chapter_summary(text) else text
    except Exception:
        return None


def _summary_excerpt(text: str) -> str:
    """保留全文或首尾，并显式标出位置，降低模型只概括开头的概率。"""
    if len(text) <= 6000:
        third = max(1, len(text) // 3)
        return (f"【开端】\n{text[:third]}\n\n【发展】\n{text[third:third * 2]}"
                f"\n\n【结尾】\n{text[third * 2:]}")
    return (f"【开端】\n{text[:2000]}\n\n【发展】\n{text[len(text)//2-1000:len(text)//2+1000]}"
            f"\n\n【结尾】\n{text[-2000:]}")


def generate_chapter_summary(llm: "ContinuationLLM", chapter_text: str,
                             max_chars: int = DEFAULT_SUMMARY_CHARS) -> str:
    """让 LLM 把整章正文压缩为 ≤max_chars 字摘要；失败返回空字符串。"""
    if not chapter_text or not chapter_text.strip():
        return ""
    text = chapter_text.strip()
    # Respect explicit small limits used by callers/tests; the product default is
    # deliberately larger, but normalization must still honour a configured cap.
    max_chars = max(20, int(max_chars or DEFAULT_SUMMARY_CHARS))
    excerpt = _summary_excerpt(text)
    prompt = SUMMARY_PROMPT.format(max_chars=max_chars, text=excerpt)
    try:
        draft = ""
        for attempt in range(2):
            request = prompt if not attempt else SUMMARY_REVIEW_PROMPT.format(
                max_chars=max_chars, text=excerpt, summary=draft)
            raw = llm.complete(
                request, system="你是小说编辑，只输出中文剧情摘要，不输出思考过程。",
                temperature=0.3 if not attempt else 0.1,
                num_predict=max_chars * 3, disable_thinking=True)
            summary = _normalize_chapter_summary(raw, max_chars)
            if validate_chapter_summary(summary):
                if attempt == 0:
                    continue
                return draft
            draft = summary
        return draft
    except Exception as e:
        logging = __import__("logging")
        logging.warning("生成章节摘要失败：%s", e)
        return ""


def load_previous_summaries(project_dir: str, before_chapter: int) -> list:
    """加载所有 chapter_summary_*.txt（章号 < before_chapter），按章号升序返回 [(num, summary), ...]。

    若没有摘要文件，自动增量生成：
      - 找到 chapters/chapter_N.txt 中章号最大的若干个，逐个调用 LLM 摘要并写盘。
      - 增量完成后再次扫描取 before_chapter 之前的全部。
    """
    # 先扫一遍已存在的
    out = _scan_existing_summaries(project_dir, before_chapter)
    if out:
        return out

    # 没找到就触发一次「补齐紧邻上一章」摘要，避免旧事件污染续写上下文。
    try:
        from core.project_manager import chapters_dir as _cd, list_chapter_files
        chap_dir = _cd(project_dir)
        existing_files = list_chapter_files(project_dir)
        candidates = [(n, p) for n, _name, p in existing_files if n < before_chapter]
        candidates.sort(key=lambda x: x[0])
        if not candidates:
            return []
        # 只取最近一章补齐
        to_fill = candidates[-1:]
        # 用 settings 没有就跳过（避免在 settings 缺失时报错）；实际生成由调用方在
        # generate_chapter 里已经准备好了 llm 和 progress，这里只做兜底懒加载
    except Exception:
        pass
    return _scan_existing_summaries(project_dir, before_chapter)


def _scan_existing_summaries(project_dir: str, before_chapter: int) -> list:
    """纯扫描：返回 [(num, summary), ...] 升序。"""
    chap_dir = chapters_dir(project_dir)
    if not os.path.isdir(chap_dir):
        return []
    import re
    pattern = re.compile(r"^chapter_summary_(\d+)\.txt$")
    out = []
    for name in os.listdir(chap_dir):
        m = pattern.match(name)
        if not m:
            continue
        n = int(m.group(1))
        if n >= before_chapter:
            continue
        s = read_chapter_summary(project_dir, n)
        if s:
            out.append((n, s))
    out.sort(key=lambda x: x[0])
    return out


def save_chapter(project_dir: str, chapter_number: int, title: str, body: str) -> str:
    """把正文写入 chapters/chapter_N.txt，返回文件路径。"""
    path = chapter_path(project_dir, chapter_number)
    header = (title or f"第{chapter_number}章").strip()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"{header}\n\n{body.strip()}\n")
    return path


def generate_chapter_by_beats(project_dir: str, settings: dict, llm: ContinuationLLM,
                              chapter_number: int = None, chapter_title: str = None,
                              beats: list = None, chars_per_beat: int = None,
                              temperature: float = None, embedding_cfg: dict = None,
                              progress=None, *, continuity_check=None) -> dict:
    """逐幕生成一章，返回统计信息。

    ``embedding_cfg`` 若提供且 ``settings.get('retrieval_in_continuation')`` 为 True，
    每幕会先从工程向量库检索最相关的母本片段塞进 prompt。

    流程：
      1. 启用前章摘要：扫描已有 chapter_summary_*.txt，缺的按需补齐
      2. 每幕循环：RAG 检索 → 拼 prompt → LLM 生成 → 清洗去重 → 落盘
      3. 整章结束后：把整章正文生成 ≤max_chars 摘要写入 chapter_summary_N.txt
    """
    beats = beats or settings.get("beats") or []
    if not beats:
        raise ValueError("没有分幕大纲（beats）。请先在“续写设定”里填写至少一幕。")

    chars_per_beat = int(chars_per_beat or settings.get("chars_per_beat", 600))
    chapter_number = int(chapter_number or settings.get("chapter_number", 101))
    chapter_title = chapter_title or settings.get("chapter_title", "") \
        or f"第{chapter_number}章"

    from core.run_log import GenerationRunLogger
    run_log = GenerationRunLogger(project_dir, chapter_number)
    run_log.write(
        "run_started", chapter_number=chapter_number, chapter_title=chapter_title,
        model=getattr(llm, "cfg", {}).get("model_name", ""),
        temperature=temperature, beats=len(beats),
    )

    style = read_style_sample(project_dir, settings)
    local_settings = dict(settings)
    if local_settings.get("use_previous_summaries", True):
        local_settings["_book_overview"] = read_book_overview(project_dir)
    local_settings["chapter_title"] = chapter_title

    # 是否启用 RAG 检索
    rag_enabled = bool(settings.get("retrieval_in_continuation", False)) and bool(embedding_cfg)
    rag_k = int(settings.get("retrieval_k_for_continuation", 3) or 3)

    # 母本为英文时，检索前把中文 query 译成英文（跨语言检索有损，翻译可挽回大部分）
    corpus_is_english = bool(settings.get("corpus_is_english", False))
    trans_cache = {}

    # 是否启用前章摘要
    summary_enabled = bool(settings.get("use_previous_summaries", True))
    summary_max_chars = int(settings.get("summary_chars", DEFAULT_SUMMARY_CHARS)
                            or DEFAULT_SUMMARY_CHARS)

    # 一次性补齐缺失的最近几章摘要
    previous = []
    if summary_enabled:
        previous = _scan_existing_summaries(project_dir, chapter_number)
        # 找出 chapter_N.txt 中章号 < 当前 的紧邻章节；只为它补摘要。
        from core.project_manager import list_chapter_files
        existing = [(n, p) for n, _name, p in list_chapter_files(project_dir)
                    if n < chapter_number]
        existing.sort(key=lambda x: x[0])
        have_nums = {n for n, _ in previous}
        missing = [(n, p) for n, p in existing[-1:] if n not in have_nums]
        for n, p in missing:
            if progress:
                progress("summary_fill", {"index": n, "total": len(missing)})
            text = read_file(p)
            if text:
                summ = generate_chapter_summary(llm, text, summary_max_chars)
                if summ:
                    write_chapter_summary(project_dir, n, summ)
                    run_log.write("summary_filled", chapter_number=n, chars=len(summ))
        previous = _scan_existing_summaries(project_dir, chapter_number)

    # 第一幕直接看上一章原文结尾；后续幕改用当前章已写正文末尾，避免重复携带。
    previous_chapter_tail = ""
    if chapter_number > 1:
        previous_path = chapter_path(project_dir, chapter_number - 1)
        if os.path.isfile(previous_path):
            previous_chapter_tail = read_file(previous_path)[-2000:]

    written = []
    beat_drafts = []
    total_dropped = 0
    total_retrieved_chars = 0

    last_summary = previous[-1][1] if previous else ""

    for i, beat in enumerate(beats, 1):
        # 检索 query 只用本幕意图；上一章摘要仅供生成衔接，不能污染召回。
        retrieved = ""
        retrieval_details = {}
        if rag_enabled:
            beat_desc = beat.get("desc", "") or ""
            query_parts = [chapter_title, beat_desc]
            query = " ".join(p for p in query_parts if p).strip()
            source_query = query
            if corpus_is_english:
                if query not in trans_cache:
                    if progress:
                        progress("translate_start", {"chars": len(query)})
                    trans_cache[query] = translate_query_to_english(llm, query)
                translated = trans_cache[query]
                if translated:
                    query = translated
            retrieved, retrieval_details = retrieve_context_for_beat(
                project_dir, embedding_cfg, query, rag_k,
                glossary=settings.get("glossary") or {}, source_query=source_query,
                corpus_is_english=corpus_is_english,
                glossary_hard_terms=settings.get("glossary_hard_terms") or [],
                return_details=True, before_chapter=chapter_number,
            )
            total_retrieved_chars += len(retrieved)
            run_log.write("retrieval_completed", beat_index=i,
                          beat_name=beat.get("name", ""), **retrieval_details)

        from core.auto_wiki import wiki_context
        beat_settings = dict(local_settings)
        # 只用本幕任务检索。章标题常覆盖另一条人物线，会把案件事实塞进校园幕。
        wiki_query = str(beat.get("desc", "") or "")
        wiki, wiki_details = wiki_context(
            project_dir, wiki_query, before_chapter=chapter_number, return_details=True)
        if wiki:
            beat_settings["_wiki_history_context"] = wiki
        run_log.write("wiki_context", beat_index=i, beat_name=beat.get("name", ""),
                      context=wiki, **wiki_details)
        prompt = build_beat_prompt(
            beat, beats, written, style, beat_settings, chars_per_beat,
            retrieved_context=retrieved,
            previous_summaries=previous[-3:] if summary_enabled else None,
            previous_chapter_tail=previous_chapter_tail if i == 1 else "",
            audit=run_log,
        )
        prompt += local_settings.get("_generation_continuity_context", "")
        if progress:
            progress("beat_start", {"index": i, "total": len(beats),
                                    "num": beat.get("num", ""),
                                    "name": beat.get("name", "")})
        llm_started = time.monotonic()
        retry_count = max(0, int(local_settings.get("beat_retry_count", 2) or 0))
        min_beat_chars = int(local_settings.get("min_beat_chars", 0) or 0)
        if min_beat_chars <= 0:
            # 默认约为目标篇幅的六分之一，既能挡住空答/残答，也允许短收束幕。
            min_beat_chars = max(40, min(160, chars_per_beat // 6))
        paras = []
        dropped = 0
        last_raw_chars = 0
        last_clean_chars = 0
        try:
            for attempt in range(retry_count + 1):
                request_prompt = prompt
                if attempt:
                    request_prompt += (
                        "\n\n【重新生成】上一次回答在移除思考过程、标题和格式标记后没有足够的小说正文。"
                        f"请重新完成本幕，至少写 {min_beat_chars} 个中文字符。"
                        "只输出本幕小说正文，不要分析、解释、标题、提纲、Markdown 或思考过程。"
                    )
                run_log.write("beat_model_request", beat_index=i, attempt=attempt + 1,
                              model=getattr(llm, "cfg", {}).get("model_name", ""),
                              prompt=request_prompt, disable_thinking=True)
                attempt_started = time.monotonic()
                raw = llm.complete(
                    request_prompt,
                    system=local_settings.get("system_prompt", ""),
                    temperature=temperature if not attempt else min(
                        float(temperature if temperature is not None else 0.8), 0.5),
                    num_predict=int(chars_per_beat * 2.6),
                    # 小说正文不需要暴露推理过程；从首次调用起就关闭 thinking。
                    # 这也避免推理占满输出额度，清洗后只剩空正文。
                    disable_thinking=True,
                )
                run_log.write("beat_model_response", beat_index=i, attempt=attempt + 1,
                              raw_response=raw, elapsed_ms=round((time.monotonic() - attempt_started) * 1000),
                              response_diagnostics=getattr(llm, "last_response_diagnostics", {}))
                text = clean_text(raw, local_settings)
                candidate, candidate_dropped = dedupe(paragraphs(text))
                candidate_chars = sum(len(p) for p in candidate)
                last_raw_chars = len(raw or "")
                last_clean_chars = candidate_chars
                if candidate_chars >= min_beat_chars:
                    paras, dropped = candidate, candidate_dropped
                    break
                run_log.write(
                    "beat_output_rejected", beat_index=i,
                    beat_name=beat.get("name", ""), attempt=attempt + 1,
                    raw_chars=last_raw_chars, cleaned_chars=candidate_chars,
                    min_chars=min_beat_chars,
                )
                if attempt < retry_count and progress:
                    progress("beat_retry", {
                        "index": i, "total": len(beats), "attempt": attempt + 2,
                        "max_attempts": retry_count + 1, "cleaned_chars": candidate_chars,
                    })
        except Exception as e:
            run_log.write("beat_failed", beat_index=i, beat_name=beat.get("name", ""),
                          elapsed_ms=round((time.monotonic() - llm_started) * 1000), error=str(e))
            run_log.write("run_failed", error=str(e))
            raise
        if not paras:
            error = (f"第 {i} 幕“{beat.get('name', '')}”连续 {retry_count + 1} 次未返回有效正文"
                     f"（清洗前 {last_raw_chars} 字符，清洗后 {last_clean_chars} 字符，"
                     f"最低要求 {min_beat_chars} 字符）")
            run_log.write("beat_failed", beat_index=i, beat_name=beat.get("name", ""),
                          elapsed_ms=round((time.monotonic() - llm_started) * 1000), error=error)
            run_log.write("run_failed", error=error)
            raise ValueError(error)
        draft_text = "\n\n".join(paras)
        if local_settings.get("continuity_llm_review", True):
            try:
                reviewed_text = _model_review_and_revise_beat(
                    llm, draft_text, beat,
                    previous_tail=previous_chapter_tail if i == 1 else (written[-1] if written else ""),
                    system=local_settings.get("system_prompt", ""),
                    temperature=min(float(temperature if temperature is not None else 0.8), 0.45),
                    num_predict=int(chars_per_beat * 2.6), run_log=run_log, beat_index=i)
                if reviewed_text != draft_text:
                    revised_paras, revised_dropped = dedupe(paragraphs(reviewed_text))
                    if sum(len(p) for p in revised_paras) >= min_beat_chars:
                        paras, dropped = revised_paras, revised_dropped
            except Exception as review_error:
                run_log.write("beat_continuity_review_failed", beat_index=i,
                              error=str(review_error))
        total_dropped += dropped
        written.extend(paras)
        next_beat = beats[i] if i < len(beats) else None
        quality_warnings = validate_beat_output(paras, beat, next_beat)
        beat_drafts.append({
            "beat_index": i,
            "num": beat.get("num", ""),
            "name": beat.get("name", ""),
            "desc": beat.get("desc", ""),
            "text": "\n\n".join(paras),
            "issues": quality_warnings,
            "status": "issues" if quality_warnings else "passed",
        })

        if continuity_check is None:
            save_chapter(project_dir, chapter_number, chapter_title, "\n\n".join(written))
        run_log.write(
            "beat_completed", beat_index=i, beat_name=beat.get("name", ""),
            elapsed_ms=round((time.monotonic() - llm_started) * 1000),
            generated_chars=sum(len(p) for p in paras), total_chars=len(body),
            dropped_duplicates=dropped, retrieved_chars=len(retrieved),
            quality_warnings=quality_warnings,
        )

        if progress:
            progress("beat_done", {
                "index": i, "total": len(beats),
                "beat_chars": sum(len(p) for p in paras),
                "total_chars": sum(len(p) for p in written),
                "dropped": dropped,
                "retrieved_chars": len(retrieved) if retrieved else 0,
                "quality_warnings": quality_warnings,
            })

    body = "\n\n".join(written)
    if continuity_check is not None:
        continuity_check("body", body)
    path = save_chapter(project_dir, chapter_number, chapter_title, body)

    # 生成并写入本章节摘要
    new_summary = ""
    if summary_enabled:
        if progress:
            progress("summary_start", {"chapter": chapter_number})
        new_summary = generate_chapter_summary(llm, body, summary_max_chars)
        if new_summary:
            write_chapter_summary(project_dir, chapter_number, new_summary)
            run_log.write("summary_created", chapter_number=chapter_number, chars=len(new_summary))
            if progress:
                progress("summary_done", {"chapter": chapter_number, "chars": len(new_summary)})
        try:
            overview = update_book_overview(
                llm, read_book_overview(project_dir),
                _scan_existing_summaries(project_dir, chapter_number + 1),
                chapter_number)
            if overview:
                write_book_overview(project_dir, overview)
                run_log.write("book_overview_updated", chapter_number=chapter_number,
                              chars=len(overview))
        except Exception as overview_error:
            run_log.write("book_overview_update_failed", chapter_number=chapter_number,
                          error=str(overview_error))

    run_log.write("run_completed", chars=len(body), beats=len(beats),
                  retrieved_chars=total_retrieved_chars, summary_chars=len(new_summary))
    return {
        "chapter_number": chapter_number,
        "chapter_title": chapter_title,
        "path": path,
        "text": body,
        "chars": len(body),
        "beats": len(beats),
        "dropped": total_dropped,
        "retrieved_chars": total_retrieved_chars,
        "summary_chars": len(new_summary) if new_summary else 0,
        "run_log_path": run_log.path,
        "beat_drafts": beat_drafts,
    }


def build_natural_chapter_prompt(settings: dict, beats: list[dict], style: str,
                                 target_chars: int, previous_summaries: list | None = None,
                                 previous_chapter_tail: str = "", retrieved_context: str = "",
                                 wiki_context: str = "", audit=None) -> str:
    """Build a whole-chapter writing brief where scenes are outcomes, not slots."""
    from core.agent_skill import skill_guidance
    guidance = skill_guidance("chapter-writing", audit=audit, stage="whole_chapter")
    from_scratch = bool(settings.get("_regenerate_from_scratch"))
    opportunities = "\n".join(
        (f"- {beat.get('name', '')}（只保留这一高层方向，重新构思具体事件）"
         if from_scratch else f"- {beat.get('name', '')}：{beat.get('desc', '')}")
        for beat in beats if isinstance(beat, dict)
    )
    scene_context = f"【可选场景参考】\n{opportunities}\n" if opportunities else ""
    summaries = "\n".join(f"- 第{number}章：{summary}" for number, summary in (previous_summaries or []))
    glossary = settings.get("glossary") or {}
    glossary_text = "\n".join(
        f"- {str(zh).strip()}" + (f"（{str(en).strip()}）" if str(en or "").strip() else "")
        for zh, en in glossary.items() if str(zh or "").strip()
    ) if isinstance(glossary, dict) else ""
    forbidden = "、".join(str(item) for item in settings.get("forbidden_words") or [])
    script_rule = "全文使用繁体字" if settings.get("traditional") else "全文使用简体字"
    return f"""{guidance}

【创作方式】
把本章作为一篇连续小说来写，不按幕逐项交差，也不要输出幕名、场景标题或结构说明。先在心中找出人物此刻最强的欲望和一条贯穿全章的行动线，让事件、关系与情绪沿因果自然生长。

{'这是一次从零重写。不得复原旧稿的场景编排；规划仅保留高层方向，具体地点、行动、参与人物、冲突载体与转折方式均须依据前章重新构思。' if from_scratch else ''}

下列规划是故事机会，不是必须逐项覆盖的清单。可以合并、改换表层事件、调整顺序或舍弃重复内容；只需守住本章核心变化、既有事实和章末方向。不要为了“用上规划”而增加会议、核对、签字、转交、复述规则或无动机转场。

若地点、任务或参与人物发生变化，正文中必须让读者自然感到触发原因：谁为什么此刻去那里，上一件事如何促成下一件事。无法自然成立的事件宁可不用。允许一场戏写到底，也允许在真正的时间、地点、视角或主要关系发生变化时自然转场。

【本书背景】
{settings.get('background', '') or '(未填写)'}

【本章回目】
{settings.get('chapter_title', '') or '(未填写)'}

【整章提纲】
{settings.get('chapter_brief', '') or '(依据上下文自然推进)'}
{planning_input_prompt(settings)}

{scene_context}

【最近章节摘要】
{summaries or '(未提供)'}

【上一章正文结尾】
{previous_chapter_tail.strip()[-2400:] or '(未提供)'}

【连续性证据】
{wiki_context[:2400] or '(未提供)'}

【母本参考】
{retrieved_context[:1800] or '(未提供)'}

【语体样本】
{style or '(未提供)'}

【固定译名】
{glossary_text or '(无)'}

【写作要求】
- 目标约 {target_chars} 个中文字符；篇幅服务故事，不为凑字重复解释。
- {script_rule}，直接输出完整小说正文，不输出标题、Markdown、提纲、分析或修改说明。
- 让人物通过行动、误解、迟疑、关系压力和选择显出情感，不由旁白解释所有意义。
- 章末应形成真实的新局面或阅读牵引，但不必机械总结。
- 人物口吻：{settings.get('character_voices', '').strip() or '沿用上下文中的人物声音'}。
{('作者禁用词句：' + forbidden) if forbidden else ''}
{settings.get('extra_requirements', '').strip()}
"""


def generate_chapter_naturally(project_dir: str, settings: dict, llm: ContinuationLLM,
                               chapter_number: int = None, chapter_title: str = None,
                               beats: list = None, chars_per_beat: int = None,
                               temperature: float = None, embedding_cfg: dict = None,
                               progress=None, *, continuity_check=None) -> dict:
    """Generate a chapter as one continuous narrative; scenes remain implicit."""
    beats = beats or settings.get("beats") or []
    if not beats and not str(settings.get("chapter_brief") or "").strip():
        raise ValueError("请先填写整章提纲或可选分幕。")
    chars_per_beat = int(chars_per_beat or settings.get("chars_per_beat", 600))
    chapter_number = int(chapter_number or settings.get("chapter_number", 101))
    chapter_title = chapter_title or settings.get("chapter_title", "") or f"第{chapter_number}章"
    planned_chars = (chars_per_beat * len(beats) if beats
                     else int(settings.get("chapter_target_chars") or 4500))
    target_chars = max(1200, min(12000, planned_chars))

    from core.run_log import GenerationRunLogger
    run_log = GenerationRunLogger(project_dir, chapter_number)
    run_log.write("run_started", chapter_number=chapter_number, chapter_title=chapter_title,
                  model=getattr(llm, "cfg", {}).get("model_name", ""),
                  temperature=temperature, generation_mode="natural_chapter")
    local_settings = dict(settings)
    if local_settings.get("use_previous_summaries", True):
        local_settings["_book_overview"] = read_book_overview(project_dir)
    local_settings["chapter_title"] = chapter_title
    style = read_style_sample(project_dir, settings)

    previous = _scan_existing_summaries(project_dir, chapter_number) if settings.get("use_previous_summaries", True) else []
    previous_chapter_tail = ""
    if chapter_number > 1:
        previous_path = chapter_path(project_dir, chapter_number - 1)
        if os.path.isfile(previous_path):
            previous_chapter_tail = read_file(previous_path)[-2400:]

    query = " ".join(filter(None, [chapter_title, str(settings.get("chapter_brief") or ""),
                                     " ".join(str(beat.get("name") or "") for beat in beats)]))
    retrieved, retrieval_details = "", {}
    if settings.get("retrieval_in_continuation", False) and embedding_cfg:
        retrieved, retrieval_details = retrieve_context_for_beat(
            project_dir, embedding_cfg, query, int(settings.get("retrieval_k_for_continuation", 3) or 3),
            glossary=settings.get("glossary") or {}, source_query=query,
            corpus_is_english=bool(settings.get("corpus_is_english", False)),
            glossary_hard_terms=settings.get("glossary_hard_terms") or [], return_details=True,
            before_chapter=chapter_number)
        run_log.write("retrieval_completed", scope="whole_chapter", **retrieval_details)

    from core.auto_wiki import wiki_context as load_wiki_context
    wiki, wiki_details = load_wiki_context(project_dir, query, before_chapter=chapter_number, return_details=True)
    run_log.write("wiki_context", scope="whole_chapter", context=wiki, **wiki_details)
    prompt = build_natural_chapter_prompt(
        local_settings, beats, style, target_chars, previous[-3:], previous_chapter_tail,
        retrieved, wiki, audit=run_log)
    prompt += local_settings.get("_generation_continuity_context", "")
    if progress:
        progress("chapter_start", {"chapter": chapter_number, "target_chars": target_chars})
    run_log.write("chapter_model_request", prompt=prompt, disable_thinking=True)
    raw = llm.complete(prompt, system=local_settings.get("system_prompt", ""),
                       temperature=temperature, num_predict=int(target_chars * 2.5),
                       disable_thinking=True)
    run_log.write("chapter_model_response", raw_response=raw,
                  response_diagnostics=getattr(llm, "last_response_diagnostics", {}))
    cleaned, dropped = dedupe(paragraphs(clean_text(raw, local_settings)))
    body = "\n\n".join(cleaned).strip()
    min_chars = max(400, min(1600, target_chars // 4))
    if len(body) < min_chars:
        error = f"整章输出过短（{len(body)} 字符，最低需要 {min_chars} 字符）"
        run_log.write("run_failed", error=error)
        raise ValueError(error)
    if continuity_check is not None:
        continuity_check("body", body)
    path = save_chapter(project_dir, chapter_number, chapter_title, body)
    summary = ""
    if settings.get("use_previous_summaries", True):
        summary = generate_chapter_summary(llm, body, int(settings.get("summary_chars", DEFAULT_SUMMARY_CHARS) or DEFAULT_SUMMARY_CHARS))
        if summary:
            write_chapter_summary(project_dir, chapter_number, summary)
            try:
                overview = update_book_overview(
                    llm, read_book_overview(project_dir),
                    _scan_existing_summaries(project_dir, chapter_number + 1), chapter_number)
                if overview:
                    write_book_overview(project_dir, overview)
            except Exception as overview_error:
                run_log.write("book_overview_update_failed", chapter_number=chapter_number,
                              error=str(overview_error))
    section = {"beat_index": 1, "num": "", "name": "完整章节", "desc": "连续叙事正文",
               "text": body, "issues": [], "status": "passed", "section_kind": "chapter"}
    run_log.write("run_completed", chars=len(body), generation_mode="natural_chapter",
                  dropped_duplicates=dropped, summary_chars=len(summary))
    if progress:
        progress("chapter_done", {"chapter": chapter_number, "chars": len(body)})
    return {"chapter_number": chapter_number, "chapter_title": chapter_title, "path": path,
            "text": body, "chars": len(body), "dropped_duplicates": dropped,
            "retrieved_chars": len(retrieved), "summary": summary, "beat_drafts": [section],
            "generation_mode": "natural_chapter"}


def generate_chapter(project_dir: str, settings: dict, llm: ContinuationLLM,
                     chapter_number: int = None, chapter_title: str = None,
                     beats: list = None, chars_per_beat: int = None,
                     temperature: float = None, embedding_cfg: dict = None,
                     progress=None, *, continuity_check=None) -> dict:
    """Generate naturally by default; retain the legacy beat loop as fallback."""
    mode = str(settings.get("chapter_generation_mode") or "natural_chapter").strip().lower()
    generator = generate_chapter_by_beats if mode in {"beats", "legacy_beats", "by_beats"} else generate_chapter_naturally
    if continuity_check is not None:
        from core.plan_continuity import plan_candidate_text

        scenes = beats or settings.get("beats") or []
        evidence = continuity_check("plan", plan_candidate_text({**settings, "beats": scenes}, bool(scenes)))
        if evidence:
            settings = dict(settings)
            settings["_generation_continuity_context"] = evidence
    return generator(project_dir, settings, llm, chapter_number, chapter_title, beats,
                     chars_per_beat, temperature, embedding_cfg, progress,
                     continuity_check=continuity_check)


def suggest_beats(settings: dict, llm: ContinuationLLM, num_beats: int = 6) -> list:
    """让模型根据背景与回目给出分幕大纲，返回 [{num,name,desc}]。"""
    prompt = f"""请为下面这一章续写内容设计 {num_beats} 幕的分幕大纲。

【本书背景】
{settings.get('background', '')}

【本章回目】
{settings.get('chapter_title', '')}

要求：
1. 每一幕推进一个新事件，避免各幕内容重复。
2. 输出严格的 JSON 数组，元素形如 {{"num": "一", "name": "四字幕名", "desc": "本幕要写的内容，60字内"}}。
3. 只输出 JSON，不要任何解释、不要 markdown 代码块。"""
    raw = llm.complete(prompt, system="你是小说结构编辑，只输出 JSON。",
                       temperature=0.7, num_predict=1200, disable_thinking=True)
    return _parse_beats(raw, num_beats)


def _first_json_object(raw: str) -> dict:
    """跳过说明或推理文本，返回回复中首个可完整解码的 JSON 对象。"""
    text = re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", raw or "",
                  flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"```(?:json)?", "", text).strip()
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("模型未返回章节规划 JSON。")




def _request_plan_json(llm: ContinuationLLM, prompt: str, num_beats: int,
                       temperature: float = 0.3, audit=None,
                       stage: str = "draft", allow_flexible_count: bool = False) -> dict:
    """请求并解析一份章节规划；这里只处理传输格式，不替代剧情审查。"""
    last_error = "模型未返回章节规划 JSON"
    from core.agent_skill import skill_guidance
    # A synopsis rewrite still rebuilds a complete plan from scene sources; it
    # is not a field-level JSON repair.  Feeding the repair reference here made
    # some providers mirror the intermediate ``scenes/index/time_anchor``
    # schema instead of returning the canonical ChapterPlan shape.
    reference = ("draft" if stage in {
        "draft", "rewrite", "acceptance_rewrite",
    } else "repair")
    prompt = skill_guidance("chapter-planning", reference, audit, stage) + "\n\n" + prompt
    if reference == "repair" and audit:
        audit.write("repair_evidence_policy", stage=stage,
                    policy="clarify_supported_or_show_new_discovery_not_invent_past")
    attempts = 1 if stage in {"editorial_patch", "acceptance_editorial_patch"} else 2
    configured_budget = int(getattr(llm, "cfg", {}).get("max_tokens", 4096) or 4096)
    # A six-beat plan with evidence fields regularly exceeds the old 2760-token
    # limit on verbose models. Keep the request within the user's provider limit,
    # while reserving enough room to close the complete JSON object.
    # In flexible mode num_beats is an upper bound, not a preferred target.
    # This keeps the model from padding a naturally short chapter to approach
    # the configured value.
    flexible_min = 1
    flexible_max = min(12, num_beats)
    output_budget = min(configured_budget, max(
        4096, (flexible_max if allow_flexible_count else num_beats) * 720))
    for attempt in range(attempts):
        request = prompt if attempt == 0 else (
            f"上次输出无法解析或结构不完整：{last_error}。"
            "请重新给出完整 JSON 对象，不要续写残缺片段。为确保输出完整，"
            "压缩各幕文字：desc 不超过 180 个汉字，known_before 与 new_facts 各最多 3 条，"
            "new_elements 通常最多 1 个；不要在不同字段重复解释同一事件。\n\n" + prompt)
        request_temperature = temperature if attempt == 0 else 0.1
        if audit:
            audit.write("model_request", stage=stage, attempt=attempt + 1,
                        temperature=request_temperature, prompt_chars=len(request),
                        prompt=request)
        started = time.monotonic()
        try:
            raw = llm.complete(
                request, system="你是小说结构编辑，只输出 JSON，不输出思考过程。",
                temperature=request_temperature,
                num_predict=output_budget, disable_thinking=True)
        except Exception as exc:
            if audit:
                audit.write("model_request_failed", stage=stage, attempt=attempt + 1,
                            elapsed_ms=round((time.monotonic() - started) * 1000),
                            error_type=type(exc).__name__, error=str(exc))
            raise
        if audit:
            audit.write("model_response", stage=stage, attempt=attempt + 1,
                        elapsed_ms=round((time.monotonic() - started) * 1000),
                        response_chars=len(raw or ""), raw_response=raw)
        try:
            from core.structured_output import validate_chapter_plan
            data = validate_chapter_plan(_first_json_object(raw))
            actual_count = len(data.get("beats") or [])
            if allow_flexible_count and flexible_min <= actual_count <= flexible_max:
                issues = _chapter_plan_issues(data, actual_count, "")
            elif allow_flexible_count:
                issues = [f"分幕数量应在 {flexible_min}～{flexible_max} 幕之间"]
            else:
                issues = _chapter_plan_issues(data, num_beats, "")
            if audit:
                audit.write("structure_check", stage=stage, attempt=attempt + 1,
                            passed=not issues, issues=issues,
                            advisory_notes=_chapter_plan_advisories(data),
                            title=str(data.get("title") or ""),
                            beats_count=len(data.get("beats") or []))
            if not issues:
                return data
            last_error = "；".join(issues)
        except ValueError as exc:
            last_error = str(exc)
            stripped = str(raw or "").rstrip()
            if stripped and not stripped.endswith("}"):
                last_error = "模型输出在完整 JSON 结束前被截断"
            if audit:
                audit.write("parse_failed", stage=stage, attempt=attempt + 1,
                            error=last_error, likely_truncated=bool(stripped and not stripped.endswith("}")),
                            output_budget=output_budget)
    raise ValueError(last_error)


_STORY_STATE_KEYS = {
    "updated_through_chapter", "story_phase", "arcs", "recent_chapter_changes",
}
_CHAPTER_STRATEGY_KEYS = {
    "chapter_role", "primary_arc", "secondary_arc", "primary_change",
    "secondary_change", "surface_story", "scene_texture", "theme_echo",
    "opening_pressure", "central_choice", "cost", "ending_change",
    "reader_question_before", "reader_question_after", "avoid_repeating",
    "hard_constraints", "desired_outcome", "preferences", "examples",
}


def _normalize_story_direction_payload(data: dict) -> tuple[dict, dict | None, dict | None]:
    """Recover common provider shape drift without inventing creative content."""
    if not isinstance(data, dict):
        return data, None, None
    state = data.get("story_state") or data.get("state")
    strategy = data.get("strategy") or data.get("chapter_strategy")
    if not isinstance(state, dict) and any(key in data for key in _STORY_STATE_KEYS):
        state = {key: data[key] for key in _STORY_STATE_KEYS if key in data}
    if not isinstance(strategy, dict) and any(key in data for key in _CHAPTER_STRATEGY_KEYS):
        strategy = {key: data[key] for key in _CHAPTER_STRATEGY_KEYS if key in data}
    normalized = dict(data)
    if isinstance(state, dict):
        normalized["story_state"] = state
    if isinstance(strategy, dict):
        normalized["strategy"] = strategy
    return normalized, state if isinstance(state, dict) else None, strategy if isinstance(strategy, dict) else None


def _destination_only(value: str) -> str:
    """Remove staged execution milestones while retaining chapter-end states."""
    text = str(value or "").strip()
    if not text:
        return ""
    process_markers = re.compile(
        r"(?:第一次|第二次|再次|复看|先.{0,12}再|至少.{0,8}次|中止后|完成后)")
    state_markers = re.compile(
        r"(?:仍|尚|未|留下|进入|成为|保持|不能|不得|等待|移交|封存|退出|拥有|失去)")
    kept = []
    for clause in re.split(r"(?<=[。；])", text):
        clause = clause.strip(" ；。")
        if not clause:
            continue
        if process_markers.search(clause):
            state_parts = [part.strip() for part in re.split(r"[，,]", clause)
                           if state_markers.search(part)]
            if not state_parts:
                continue
            clause = state_parts[-1]
            clause = re.sub(r"(?:后续)?谨慎复看(?:安排)?", "后续处理", clause)
        kept.append(clause)
    return "；".join(kept[:5]).strip("；")


def _compact_chapter_strategy(strategy: dict) -> dict:
    """Keep the creative contract a boundary instead of a growing checklist."""
    compact = dict(strategy or {})
    constraints = list(compact.get("hard_constraints") or [])
    multi_pattern = re.compile(
        r"(?:至少.{0,10}(?:两|2)次|(?:两|2)次.{0,16}(?:残影|视认|观察)|"
        r"第二次.{0,20}(?:观察|残影|视认)|(?:观察|残影|视认).{0,30}第二次)")
    forbid_pattern = re.compile(r"(?:不|不得|禁止).{0,12}(?:第二次|再次).{0,12}(?:残影|视认|观察)")
    if (any(multi_pattern.search(str(item)) for item in constraints)
            and any(forbid_pattern.search(str(item)) for item in constraints)):
        constraints = [item for item in constraints
                       if not multi_pattern.search(str(item))
                       and not forbid_pattern.search(str(item))]
        constraints.append(
            "相关异常只形成一次正式共同视认记录；既有的协作、地点、时限、记录与见证边界继续有效，"
            "分工或环境变化作为同一持续观察过程中的阶段变化处理，不得拆成第二次观察；"
            "异常保持局部且原因未明。")
        compact["contract_resolution"] = "已将相互冲突的多次呈现与禁止再次呈现合并为一次持续观察。"
    compact["hard_constraints"] = constraints[:8]
    compact["desired_outcome"] = _destination_only(compact.get("desired_outcome") or "")
    compact["preferences"] = list(compact.get("preferences") or [])[:4]
    compact["examples"] = list(compact.get("examples") or [])[:3]
    compact["avoid_repeating"] = list(compact.get("avoid_repeating") or [])[:8]
    return compact


def _request_story_direction(settings: dict, llm: ContinuationLLM,
                             project_dir: str | None, audit=None,
                             feedback: str = "", recent_context: str = "") -> dict:
    """Build a chapter strategy from durable cross-chapter movement."""
    from core.agent_skill import skill_guidance
    from core.story_state import story_direction_context, save_story_state
    from core.structured_output import validate_story_direction
    chapter_number = int(settings.get("chapter_number") or 0)
    context = (story_direction_context(project_dir, chapter_number)
               if project_dir and chapter_number else {
                   "stored_state": {}, "latest_saved_chapter": max(0, chapter_number - 1),
                   "recent_summaries": []})
    if project_dir and chapter_number:
        from core.narrative_analysis import latest_narrative_guidance
        analysis_guidance = latest_narrative_guidance(project_dir, chapter_number)
        if analysis_guidance:
            context["recent_narrative_analysis"] = analysis_guidance
    guidance = skill_guidance("story-direction", audit=audit, stage="story_direction")
    prompt = f"""{guidance}

【目标章节】第 {chapter_number} 章
【全书背景】
{settings.get('background', '')}
【全书附加规则】
{settings.get('extra_requirements', '')}
【长期故事状态与最近章节摘要】
{json.dumps(context, ensure_ascii=False)}
【近期连续性正文与摘要｜事实依据，不是必须照搬的情节模板】
{recent_context[:7500] or '（未提供）'}
【本章已有目标】
{settings.get('chapter_brief', '') or '（尚未填写，由你根据长期故事状态提出）'}
【用户本次要求】
{current_creation_request(settings) or '（无额外要求）'}
【上一轮推进审查反馈】
{feedback or '（首次制定策略）'}

输出 JSON：
{{"story_state":{{"updated_through_chapter":整数,"story_phase":{{"name":"阶段","current_pressure":"当前压力","expected_transition":"下一步变化"}},"arcs":[{{"id":"稳定短标识","name":"故事线","priority":"primary或secondary","current_state":"当前状态","last_material_change_chapter":整数,"recent_methods":["近期反复使用的场景功能"],"open_questions":["读者期待"],"next_pressure":"下一步压力"}}],"recent_chapter_changes":[{{"chapter":整数,"material_changes":["实质变化"],"scene_functions":["场景功能"]}}]}},"strategy":{{"chapter_role":"本章作用","primary_arc":"主线标识","secondary_arc":"支线标识或空","primary_change":"主线必须发生的变化","secondary_change":"支线的人物变化或空","surface_story":"人物当下真正经历的表层故事","scene_texture":{{"setting":"主要空间","interaction":"主要互动方式","tone":"情绪质感","spectacle":"可感官体验或空"}},"theme_echo":"主题如何只在选择或后果中产生隐约回声，不写主题口号","opening_pressure":"开场压力","central_choice":"核心选择","cost":"选择的代价或风险","ending_change":"章末局面变化","reader_question_before":"章前读者问题","reader_question_after":"章后升级的问题","avoid_repeating":["应避免重复的场景功能"],"hard_constraints":["不可违背的正文事实或明确禁区，最多8条"],"desired_outcome":"本章结束时必须抵达的状态，用一至三句整体描述","preferences":["可采用但不强制逐项覆盖的方向，最多4条"],"examples":["只供启发、不得逐项执行的例子，最多3条"]}}}}

story_state 只根据已保存章节更新；strategy 可以采用用户对未来情节的要求。先把创作输入整理为 hard_constraints、desired_outcome、preferences、examples：中间执行步骤不得自动升级为硬约束；多个结果不得各自绑定一场戏；示例只能启发，不能逐项覆盖。若原要求存在幕数下限、次数下限，或“至少出现多次”与“不得再次出现”之类互相牵制的执行条件，而用户没有明确把次数本身设为不可更改事实，应将次数与执行方式从 hard_constraints 移出，在 desired_outcome 中合并成整体效果；不得用改名、换地点或换感官制造形式不同、功能重复的事件。上一轮审查反馈只用于改变整章的因果组织，不得逐条转写成新的硬约束、场景或修复任务。story_blueprint 中 facts 是正文依据；planning_scope 只提供本章相关方向，其中 route_authority=binding 是必须遵守的用户锁定设计，advisory 中的创意可调整表层实现。theme_compass 只作为潜台词，不得把主题名词当作本章任务。recent_narrative_analysis 只能作为避免重复的参考。最近章节变化只保留最近 6 章。只输出完整 JSON。"""
    result = None
    partial_state = None
    partial_strategy = None
    last_error = "模型未返回故事方向 JSON"
    for attempt in range(2):
        if attempt == 0:
            request = prompt
        elif partial_state and not partial_strategy:
            request = f"""上次已经成功生成 story_state，现只补充第 {chapter_number} 章的 strategy，不要重复 story_state。
【已生成的故事状态】
{json.dumps(partial_state, ensure_ascii=False)}
【本章已有目标】
{settings.get('chapter_brief', '') or '承接最新正文并形成有效推进'}
【用户本次要求】
{current_creation_request(settings) or '（无额外要求）'}
只输出 JSON：{{"strategy":{{"chapter_role":"本章作用","primary_arc":"主线标识","secondary_arc":"支线标识或空","primary_change":"主线变化","secondary_change":"支线变化或空","surface_story":"人物实际经历的表层故事","scene_texture":{{"setting":"空间","interaction":"互动方式","tone":"情绪质感","spectacle":"感官体验或空"}},"theme_echo":"只在选择和后果中产生的主题回声","opening_pressure":"开场压力","central_choice":"核心选择","cost":"整章关键选择的代价","ending_change":"章末变化","reader_question_before":"章前问题","reader_question_after":"章后问题","avoid_repeating":["避免重复功能"],"hard_constraints":["正文事实和禁区"],"desired_outcome":"章末整体状态","preferences":["非强制方向"],"examples":["仅供启发的例子"]}}}}。不要输出分析、Markdown 或 chapter_outline。"""
        elif partial_strategy and not partial_state:
            request = f"""上次已经成功生成 strategy，现只补充截至第 {max(0, chapter_number - 1)} 章的 story_state，不要重复 strategy。
【长期状态依据】
{json.dumps(context, ensure_ascii=False)}
只输出 JSON：{{"story_state":{{"updated_through_chapter":整数,"story_phase":{{}},"arcs":[],"recent_chapter_changes":[]}}}}。只记录已保存正文，不输出分析或 Markdown。"""
        else:
            request = (f"上次故事方向无法解析：{last_error}。请压缩说明并重新输出完整 JSON；"
                       "不要输出分析过程、Markdown、chapter_outline 或额外字段说明。\n\n" + prompt)
        if audit:
            audit.write("story_direction_request", attempt=attempt + 1,
                        prompt_chars=len(request), prompt=request)
        raw = llm.complete(request, system="你是长篇小说故事主编，只输出 JSON。",
                           temperature=0.25 if attempt == 0 else 0.1,
                           num_predict=3200, disable_thinking=True)
        if audit:
            audit.write("story_direction_response", attempt=attempt + 1,
                        response_chars=len(raw or ""), raw_response=raw)
        try:
            parsed = _first_json_object(raw)
            normalized, found_state, found_strategy = _normalize_story_direction_payload(parsed)
            partial_state = found_state or partial_state
            partial_strategy = found_strategy or partial_strategy
            if partial_state and partial_strategy:
                normalized = {"story_state": partial_state, "strategy": partial_strategy}
            result = validate_story_direction(normalized)
            result["strategy"] = _compact_chapter_strategy(result["strategy"])
            break
        except ValueError as exc:
            last_error = str(exc)
    if result is None:
        raise ValueError(last_error)
    state = result["story_state"]
    state["updated_through_chapter"] = int(context.get("latest_saved_chapter") or 0)
    state["recent_chapter_changes"] = list(state.get("recent_chapter_changes") or [])[-6:]
    if project_dir:
        save_story_state(project_dir, state)
    return result


def _review_story_progress(llm: ContinuationLLM, plan: dict, strategy: dict,
                           story_state: dict, audit=None) -> dict:
    """Judge semantic movement across chapters without token/date heuristics."""
    from core.agent_skill import skill_guidance
    from core.structured_output import validate_progress_review
    guidance = skill_guidance("story-direction", audit=audit, stage="progress_review")
    prompt = f"""{guidance}

【本章策略】
{json.dumps(strategy, ensure_ascii=False)}
【近期故事状态】
{json.dumps(story_state, ensure_ascii=False)}
【当前候选分幕】
{json.dumps(plan, ensure_ascii=False)}

忽略人物名、地点、日期和道具名称，比较实际场景功能。先把候选作为完整章节判断：是否形成“人物欲望受到压力 → 至少一次关键选择或不可回避的行动 → 可感后果与章末变化”的整体弧线，并实现本章策略。不要逐幕检查目标、阻力、选择、代价和变化是否齐全；transition、reaction、atmosphere、setup 幕可以没有独立代价或重大状态变化，只要在整章节奏中有清楚作用。不要因为保持谜团、安静场景或单幕只负责连接而判失败。
如果连续约三幕都让人物阅读、核对、汇报、签字、解释、开会或等待，即使人物、地点和材料不同，也属于相同互动机制的流程堆积。若冲突与代价只写在结构字段中，没有通过人物言行、受阻行动或后果实际发生，也不算有效推进。候选若只是让人物解释蓝图主题、重复制度程序，或把抽象命题直接当作对话内容，即使字段齐全也应建议改用人物欲望、关系摩擦、行动和后果承载潜台词。主题回声不明显不能单独判失败。
通过前先做一次整章合并测试：幕表示自然场景，不表示一次场景内部的发现、争执、决定等节拍。如果相邻两幕没有明确的离场、时间跳跃或主要互动关系转换，仍处于同一时空并围绕同一主要冲突和决定过程，即使人物目标字段不同，也必须视为同一场戏；合并后不损失独立变化时判定未推进。如果删除某幕不影响因果、人物关系和章末状态，也说明该幕尚未成立。不要用给重复幕新增小故障或新物件的方式修复，应重新组织整场戏。
只输出 JSON：{{"progressed":true或false,"summary":"整体判断","repeated_functions":[{{"current_beats":[幕号],"previous_chapters":[章号],"reason":"实际重复功能"}}],"missing_change":"缺失的实质变化或空","strategy_revision":"未推进时应怎样调整章节策略；已推进时为空"}}。"""
    if audit:
        audit.write("progress_review_request", prompt_chars=len(prompt), prompt=prompt)
    raw = llm.complete(prompt, system="你只判断跨章节故事推进并输出 JSON。",
                       temperature=0.1, num_predict=1400, disable_thinking=True)
    if audit:
        audit.write("progress_review_response", response_chars=len(raw or ""), raw_response=raw)
    return validate_progress_review(_first_json_object(raw))


def _request_chapter_synopsis(settings: dict, llm: ContinuationLLM, strategy: dict,
                              previous_context: str, audit=None,
                              revision_feedback: str = "") -> str:
    """Expand a strategy into continuous story movement before any beat schema exists."""
    contract = {
        "hard_constraints": list(strategy.get("hard_constraints") or [])[:5],
        "desired_outcome": (str(strategy.get("desired_outcome") or "").strip()
                            or str(strategy.get("ending_change") or "").strip()
                            or str(strategy.get("primary_change") or "").strip()),
        "preferences": list(strategy.get("preferences") or [])[:2],
        "examples": list(strategy.get("examples") or [])[:1],
    }
    narrative_direction = {
        key: strategy.get(key) for key in
        ("opening_pressure", "central_choice", "cost", "avoid_repeating")
        if strategy.get(key) not in (None, "", [])
    }
    ending_destination = _destination_only(strategy.get("ending_change") or "")
    if ending_destination:
        narrative_direction["ending_change"] = ending_destination
    fixed_scenes = settings.get("_fixed_beat_count")
    fixed_scenes = fixed_scenes if type(fixed_scenes) is int and 1 <= fixed_scenes <= 12 else None
    scene_ceiling = fixed_scenes or max(1, min(12, int(settings.get("beats_per_chapter") or 10)))
    scene_count_rule = (f"用户明确要求固定 {fixed_scenes} 个场景，必须恰好输出该数量。"
                        if fixed_scenes else
                        f"实际需要几个场景就输出几个，不接近任何目标数量。仅出于输出安全，最多 {scene_ceiling} 个场景。")
    prompt = f"""你是长篇小说的章节主编。请先把本章写成可连续演出的场景化叙事梗概。场景边界将在这一步确定，后续步骤只负责结构化，不能再次拆分剧情。

【本章叙事方向｜不是逐项任务清单】
{json.dumps(narrative_direction, ensure_ascii=False)}
【创作契约】
{json.dumps(contract, ensure_ascii=False)}
【上一章结尾与近期连续性】
{previous_context[:6000] or '（未提供）'}
【上一轮整章审查反馈】
{revision_feedback or '（首次展开）'}

使用“【场景】”作为自然场景分隔符，不编号、不写幕名、不输出 JSON。每个场景块写连续叙事；{scene_count_rule}
先写人物进入本章时真正想做什么，让阻力来自人物立场、现实限制或行动后果；让一个动作自然引出下一个动作。至少有一次关键选择通过人物言行实际发生，并让代价在后续反应中可见。安静过渡可以只负责情绪、关系或时空连接，不必制造危机。
把属于同一地点、同一主要冲突和同一决定过程的内容写成一场连续戏，不要把“提出决定、确认决定、签署决定”拆成三场。配角要影响处置时，优先让其拒绝背书、撤回支持、提出不同选择或迫使主角承担关系后果；不要为了给配角制造作用而临时增加重复抄件、编号错误、保管差错、新证据或神秘物件。主题只作为潜台词，不让人物宣讲规则或总结道理。
任何新任务、新地点或临时参与者都必须从前文已经发生的事情中获得直接动机；若找不到“为什么现在去那里做这件事”，就舍弃该安排，不能靠任务单、批准书或一段补叙强行建立联系。
根据本章内容自由选择表现重心；不同场景可以依靠对话、行动、关系摩擦、气氛、幽默、魔法体验或内心变化成立，不要求每场同时具备固定元素。不要按用户要求的条目数分场，多项要求可以在同一场戏中交织完成。同一观察、调查或关系过程中的多次短暂现象，可以在一场连续戏或简短蒙太奇中完成；“不同时间、地点或感官”不自动构成多个场景。若两段内容采用相同的“发现—制止—记录—离开”反应链，应重组人物选择，而不是仅更换异常外观。
hard_constraints 只控制事实边界与禁区；desired_outcome 只规定故事最终抵达哪里，不规定中间步骤。preferences 可自由取舍组合，examples 不能逐项覆盖。先让人物行动形成一条连续因果，再确认结果自然抵达，不要反过来为清单逐条配戏。
整章只选择一条最有张力的持续行动线作为现场核心；输入中若仍出现“第一次、第二次、中止、复看、随后”等阶段描述，只把它们理解为可能素材或前后状态，不得逐项演出。一个核心选择及其直接后果足以完成章节，不为展示所有过程另起复核、汇总、备案或私人记录场景。
只输出叙事梗概正文。"""
    if audit:
        audit.write("chapter_synopsis_request", prompt_chars=len(prompt), prompt=prompt)
    try:
        raw = llm.complete(prompt, system="你只写连续的章节叙事梗概，不输出分幕或 JSON。",
                           temperature=0.55, num_predict=2400, disable_thinking=True)
    except Exception as exc:
        if audit:
            audit.write("chapter_synopsis_failed", error_type=type(exc).__name__, error=str(exc))
        return ""
    text = re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", raw or "",
                  flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"```(?:markdown|text)?", "", text, flags=re.IGNORECASE).strip()
    if audit:
        audit.write("chapter_synopsis_response", response_chars=len(text), synopsis=text)
    return text


def _chapter_synopsis_scenes(synopsis: str, ceiling: int) -> list[str]:
    """Read scene boundaries chosen by the synopsis model; never invent boundaries here."""
    text = str(synopsis or "").strip()
    if not text:
        return []
    standard = r"【场景(?:\s*\d+)?】"
    if re.search(standard, text):
        parts = [part.strip() for part in re.split(standard, text) if part.strip()]
    else:
        # Some providers preserve the requested scene boundaries but replace
        # the literal marker with standalone location/title headings such as
        # 【监督复核室】.  Treat those headings as boundaries instead of failing
        # an otherwise usable synopsis or asking the model to rewrite content.
        custom = r"(?m)^\s*【(?!场景(?:\s*\d+)?】)[^】\r\n]{1,40}】\s*$"
        if not re.search(custom, text):
            return []
        parts = [part.strip() for part in re.split(custom, text) if part.strip()]
    if len(parts) > ceiling:
        raise ValueError(f"场景化梗概超过安全上限：{len(parts)} 个场景，最多 {ceiling} 个")
    return parts


def _review_chapter_plan(llm: ContinuationLLM, draft: dict, num_beats: int,
                         previous_context: str, wiki_history: str,
                         chapter_goal: str, audit=None, project_dir=None,
                         chapter_number=None, progress=None, creative_request='',
                         preserve_beat_count: bool = False) -> list[dict]:
    """让独立审查轮只找问题，不让它一边批评一边重写。"""
    from core.plan_evidence import evidence_sources, verify_issue, continuity_state_records
    sources = evidence_sources(previous_context[:7500], wiki_history[:1800], draft)
    state_records = continuity_state_records(wiki_history[:1800])
    from core.plan_review_check import creative_requirement_items
    requirement_items = creative_requirement_items(creative_request)
    for requirement in requirement_items:
        sources.append({'id':requirement['id'],'kind':'user_request',
                        'label':'本次创作目标（不是历史证据）','text':requirement['text']})
    from core.agent_skill import skill_guidance
    guidance = skill_guidance("chapter-planning", "review", audit, "review")
    prompt = f"""{guidance}

【本章目标】
{chapter_goal or '承接上一章，自然推进情节'}
【本次原始创作要求】
{creative_request or '（无额外本次要求）'}
【程序登记的创作目标编号】
{json.dumps(requirement_items, ensure_ascii=False)}
【结构化连续性状态｜用于区分人物、物件状态和未确认关系】
{json.dumps(state_records, ensure_ascii=False)}
【分类证据目录｜逐条引用对应来源编号】
{json.dumps(sources, ensure_ascii=False)}
候选当前包含 {num_beats} 幕。地点和时间只按叙事连续性判断，不要求每幕有具体日期、钟点或移动路线；普通转场、省略等待、回忆、倒叙和并行叙事均可成立。无法确认时标记 uncertain，不要补造事实。{'用户明确要求固定幕数，审查不得建议改变数量。' if preserve_beat_count else '当前数量不是目标；若相邻内容属于同一自然场景，必须指出并建议合并，允许重写后少于当前幕数。'}只返回本步骤的 JSON 审查结果。"""

    try:
        if audit:
            audit.write("review_request", prompt_chars=len(prompt), prompt=prompt)
        started = time.monotonic()
        if project_dir and chapter_number:
            from core.planning_research import research_review
            from core.structured_output import validate_plan_review
            def parse_review(raw):
                return validate_plan_review(_first_json_object(raw))
            data = research_review(llm, prompt, sources, project_dir, int(chapter_number),
                                   parse_review, audit=audit, progress=progress,
                                   num_predict=max(1600, num_beats * 300))
        else:
            raw = llm.complete(
                prompt, system="你只负责审查章节规划并输出 JSON，不负责续写正文。",
                temperature=0.1, num_predict=max(1600, num_beats * 300),
                disable_thinking=True)
            if audit:
                audit.write("review_response",
                            elapsed_ms=round((time.monotonic() - started) * 1000),
                            response_chars=len(raw or ""), raw_response=raw)
            from core.structured_output import validate_plan_review
            data = validate_plan_review(_first_json_object(raw))
        issues = data.get("issues")
        if not isinstance(issues, list):
            if audit:
                audit.write("review_parse_failed", error="issues 不是数组")
            return [{"severity": "low", "scope": "审查流程", "problem": "初审未完成：issues 不是数组",
                     "check_failed": True}]
        result = [item for item in issues if isinstance(item, dict) and item.get("problem")][:8]
        from core.plan_review_check import goal_check_issues
        result.extend(goal_check_issues(data, creative_request, sources))
        for item in result:
            verify_issue(item, sources)
        for index, item in enumerate(result, 1):
            item['issue_id'] = f'R{index:02}'
        # 未回答的疑问进入持久化提醒，但不参与自动修补。
        uncertainties = data.get("uncertainties")
        if isinstance(uncertainties, list):
            for note in uncertainties[:8]:
                problem = str(note.get("problem") or "") if isinstance(note, dict) else str(note or "")
                if problem.strip():
                    result.append({"severity": "low", "scope": "历史查证待确认",
                                   "problem": problem, "evidence_state": "uncertain",
                                   "evidence_verified": False, "citations": [],
                                   "evidence_status": "查阅后仍有疑问，仅提醒，不自动修补"})
        if audit:
            audit.write("review_evidence_sources", sources=sources)
            audit.write("review_parsed", issues_count=len(result), issues=result)
            audit.write('creative_goal_checks', stage='review',
                        request=creative_request, checks=data.get('requirement_checks', []))
        return result
    except Exception as exc:
        # 审查轮失败不应抹掉一份结构有效的初稿。
        if audit:
            audit.write("review_parse_failed", error_type=type(exc).__name__, error=str(exc))
        return [{"severity": "low", "scope": "审查流程", "problem": f"初审未完成：{exc}",
                 "check_failed": True}]


def _validate_rewritten_plan(llm: ContinuationLLM, draft: dict, rewritten: dict,
                             review_issues: list[dict], num_beats: int,
                             previous_context: str, audit=None, creative_request='') -> dict:
    """重写后只做验收，避免审查意见在改写过程中被解决一半或引入新问题。"""
    from core.agent_skill import skill_guidance
    guidance = skill_guidance("chapter-planning", "acceptance", audit, "acceptance")
    from core.plan_review_check import creative_requirement_items
    requirement_items = creative_requirement_items(creative_request)
    prompt = f"""{guidance}

【近期连续性上下文】
{previous_context[:7500] or '（未提供）'}
【初稿】
{json.dumps(draft, ensure_ascii=False)}
【初审意见】
{json.dumps(review_issues, ensure_ascii=False)}
【本次原始创作要求，须同时验收】
{creative_request or '（无额外本次要求）'}
【程序登记的创作目标编号】
{json.dumps(requirement_items, ensure_ascii=False)}
【重写稿】
{json.dumps(rewritten, ensure_ascii=False)}

只返回本步骤验收 JSON，不重写规划。"""

    if audit:
        audit.write("acceptance_request", prompt_chars=len(prompt), prompt=prompt)
    started = time.monotonic()
    try:
        from core.model_response import complete_review
        raw = complete_review(
            llm, prompt, audit=audit, progress=None, event_prefix="acceptance",
            response_event="acceptance_response",
            system="你只验收章节规划并输出 JSON，不重写正文或规划。",
            temperature=0.1, num_predict=max(1600, num_beats * 300),
            disable_thinking=True)
        data = _first_json_object(raw)
        from core.plan_review_check import acceptance_coverage
        coverage = acceptance_coverage(review_issues, data)
        from core.plan_review_check import goal_check_issues
        from core.plan_evidence import evidence_sources
        goal_issues = goal_check_issues(data, creative_request, evidence_sources('', '', rewritten))
        if any(not isinstance(data.get(key), list) for key in
               ("unresolved", "new_issues", "editorial_notes")):
            raise ValueError("验收结果缺少完整问题数组")
        unresolved = [item for item in data["unresolved"] if isinstance(item, dict) and item.get("problem")]
        unresolved.extend(goal_issues)
        new_issues = [item for item in data["new_issues"] if isinstance(item, dict) and item.get("problem")]
        notes = data["editorial_notes"]
        result = {"passed": not (unresolved or new_issues),
                  "unresolved": unresolved[:8], "new_issues": new_issues[:8],
                  "editorial_notes": notes[:8], "checked_issues": coverage,
                  "requirement_checks": data.get('requirement_checks', [])}
        if audit:
            audit.write("acceptance_parsed", **result)
        return result
    except Exception as exc:
        if audit:
            audit.write("acceptance_failed", error_type=type(exc).__name__, error=str(exc))
        return {"passed": None, "unresolved": [], "new_issues": [],
                "editorial_notes": [], "check_failed": str(exc)}


@observe('planning.generate')
def suggest_chapter_plan(settings: dict, llm: ContinuationLLM, num_beats: int,
                         previous_context: str = "", wiki_history: str = "",
                         progress: Callable[[str], None] | None = None,
                         audit=None, stage_runner=None, project_dir=None) -> dict:
    """为新章提出回目和分幕；只返回建议，不自动覆盖已保存计划。"""
    settings = {**settings, '_planning_mode':'rebuild'}
    creative_request = current_creation_request(settings)
    chinese_counts = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
                      "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}
    fixed_target = settings.get("_fixed_beat_count")
    if type(fixed_target) is not int:
        fixed_target = None
        match = re.search(
            r"(?:必须|固定|恰好|严格|保持)[^。；\n]{0,40}?(1[0-2]|[1-9]|十一|十二|十|一|二|三|四|五|六|七|八|九)\s*幕",
            creative_request)
        if match:
            token = match.group(1)
            fixed_target = int(token) if token.isdigit() else chinese_counts.get(token)
    fixed_count = isinstance(fixed_target, int) and 1 <= fixed_target <= 12
    if fixed_count:
        num_beats = fixed_target
        settings["_fixed_beat_count"] = fixed_target
    beat_ceiling = num_beats
    from core.plan_evidence import continuity_state_records
    continuity_records = continuity_state_records(wiki_history[:2200])
    def run_stage(name, function, *args, **kwargs):
        if stage_runner:
            return stage_runner(name, lambda: function(*args, **kwargs))
        return function(*args, **kwargs)
    def request_scene_synopsis(stage, strategy, feedback=""):
        """Generate scene prose and repair provider-specific heading drift once."""
        synopsis = run_stage(stage, _request_chapter_synopsis,
                             settings, llm, strategy, previous_context,
                             audit=audit, revision_feedback=feedback)
        scenes = _chapter_synopsis_scenes(synopsis, beat_ceiling)
        if scenes:
            return synopsis, scenes
        format_feedback = ((feedback + "\n") if feedback else "") + (
            "上次内容可以保留，但场景标题格式无效。必须把每个自然场景的标题统一替换为字面量"
            "【场景】，不得使用【地点】、【人物】或自定义标题；每个场景前都要重复写【场景】。")
        synopsis = run_stage(stage + "_format_retry", _request_chapter_synopsis,
                             settings, llm, strategy, previous_context,
                             audit=audit, revision_feedback=format_feedback)
        return synopsis, _chapter_synopsis_scenes(synopsis, beat_ceiling)
    if progress:
        progress("正在判断长期故事阶段与本章实质变化（策略阶段）")
    direction = run_stage("strategy", _request_story_direction,
                          settings, llm, project_dir, audit=audit,
                          recent_context=previous_context)
    story_state = direction["story_state"]
    chapter_strategy = direction["strategy"]
    def review_contract(strategy):
        return json.dumps({
            "hard_constraints": list(strategy.get("hard_constraints") or [])[:8],
            "desired_outcome": (strategy.get("desired_outcome") or
                                strategy.get("ending_change") or
                                strategy.get("primary_change") or ""),
        }, ensure_ascii=False)
    contract_request = review_contract(chapter_strategy)
    if audit:
        audit.write("creative_contract_prepared",
                    hard_constraints=chapter_strategy.get("hard_constraints") or [],
                    desired_outcome=chapter_strategy.get("desired_outcome") or
                                    chapter_strategy.get("ending_change") or "",
                    preferences=chapter_strategy.get("preferences") or [],
                    examples=chapter_strategy.get("examples") or [])
    if progress:
        progress("正在把章节策略展开为连续叙事梗概（暂不分幕）")
    chapter_synopsis, scene_blocks = request_scene_synopsis("synopsis", chapter_strategy)
    if not scene_blocks:
        raise ValueError("场景化梗概未形成可识别的自然场景")
    if fixed_count and len(scene_blocks) != fixed_target:
        raise ValueError(f"用户要求固定 {fixed_target} 幕，但场景化梗概形成了 {len(scene_blocks)} 个场景")
    num_beats = len(scene_blocks)

    def build_draft_prompt(strategy, synopsis, scenes):
        scene_source = "\n\n".join(
            f"【场景源 {index}】\n{scene}" for index, scene in enumerate(scenes, 1))
        contract = {
            "hard_constraints": list(strategy.get("hard_constraints") or [])[:8],
            "desired_outcome": (strategy.get("desired_outcome") or
                                strategy.get("ending_change") or
                                strategy.get("primary_change") or ""),
        }
        return f"""【程序指定目标章节】
第 {settings.get('chapter_number', '')} 章。场景化梗概已经确定 {len(scenes)} 个自然场景；严格一份“场景源”对应一幕，保持原顺序。此步骤只负责结构化，不得拆分、合并、新增场景或重新设计剧情。结构字段从场景中提取；真实不存在的 goal、obstacle、choice、cost、change 使用空字符串，不得为了填字段补造事件。
{'用户明确指定固定幕数，本次场景源已按该数量生成。' if fixed_count else '本次输入中“建议、至少、不少于、默认”等幕数措辞均已由场景化概要阶段消化，不再约束结构化输出；唯一有效数量是上述场景源数量。'}
【全书背景】
{settings.get('background', '')}
【全书附加规则】
{settings.get('extra_requirements', '')}
【近期连续性上下文】
{previous_context[:7500] or '（未提供）'}
【最近 Wiki 原文依据】
{wiki_history[:2200] or '（未提供）'}
【结构化连续性状态｜人物、物件及关系的已知边界】
{json.dumps(continuity_records, ensure_ascii=False)}
【长期故事状态｜用于判断跨章推进，不替代正文事实】
{json.dumps(story_state, ensure_ascii=False)}
【创作契约｜只用于核对事实边界和章末结果，不得据此新增场景】
{json.dumps(contract, ensure_ascii=False)}
【场景化叙事梗概｜场景边界是本步骤的唯一结构来源】
{scene_source}
不得把用户要求的不同条目各自分配成新幕；不得把场景源内部的提出、争执、决定、签署或反应拆开。只返回包含 {len(scenes)} 幕的完整规划 JSON。"""

    prompt = build_draft_prompt(chapter_strategy, chapter_synopsis, scene_blocks)

    if progress:
        progress("正在根据章节策略生成分幕初稿")
    if audit:
        audit.write("context_prepared", num_beats=num_beats,
                    target_chapter_number=settings.get("chapter_number"),
                    previous_summary_available="【上一章摘要】" in previous_context,
                    previous_opening_available="正文开头定位】" in previous_context,
                    previous_plan_reference_used="【上一章规划参考" in previous_context,
                    background_chars=len(str(settings.get('background') or '')),
                    rules_chars=len(str(settings.get('extra_requirements') or '')),
                    continuity_chars=len(previous_context), wiki_chars=len(wiki_history),
                    goal=str(settings.get('chapter_brief') or ''),
                    chapter_requirements=str(settings.get('chapter_requirements') or ''))
        audit.write('planning_input_layers', **planning_inputs(settings))
    try:
        draft = run_stage("draft", _request_plan_json, llm, prompt, num_beats, temperature=0.4,
                          audit=audit, stage="draft", allow_flexible_count=False)
    except ValueError as exc:
        raise ValueError(f"章节规划初稿未通过：{exc}") from exc
    if audit:
        audit.write("beat_count_selected", safety_ceiling=beat_ceiling,
                    actual_count=num_beats, policy="synopsis_scene_boundaries")
    if progress:
        progress(f"场景化梗概形成 {num_beats} 个自然场景，正在按一场一幕结构化")

    if progress:
        progress("正在比较近期章节功能与本章实质推进")
    try:
        progress_review = run_stage("progress_review", _review_story_progress,
                                    llm, draft, chapter_strategy, story_state, audit=audit)
    except Exception as exc:
        progress_review = {"progressed": True,
                           "summary": "跨章推进审查未完成，候选仍交由连续性审查。",
                           "repeated_functions": [], "missing_change": "",
                           "strategy_revision": "", "check_failed": str(exc)}
        if audit:
            audit.write("progress_review_incomplete", error_type=type(exc).__name__, error=str(exc))
    if not progress_review.get("progressed"):
        if progress:
            progress("候选仍在重复近期场景功能，正在调整章节策略并重新规划一次")
        feedback = (str(progress_review.get("summary") or "") + "\n" +
                    str(progress_review.get("missing_change") or "") + "\n" +
                    str(progress_review.get("strategy_revision") or ""))
        revised_direction = run_stage("strategy_retry", _request_story_direction,
                                      settings, llm, project_dir, audit=audit, feedback=feedback,
                                      recent_context=previous_context)
        story_state = revised_direction["story_state"]
        chapter_strategy = revised_direction["strategy"]
        contract_request = review_contract(chapter_strategy)
        if progress:
            progress("正在按整章反馈重写连续叙事梗概")
        chapter_synopsis, scene_blocks = request_scene_synopsis(
            "synopsis_retry", chapter_strategy, feedback)
        if not scene_blocks:
            raise ValueError("重写后的场景化梗概缺少【场景】边界")
        if fixed_count and len(scene_blocks) != fixed_target:
            raise ValueError(f"用户要求固定 {fixed_target} 幕，但重写梗概形成了 {len(scene_blocks)} 个场景")
        num_beats = len(scene_blocks)
        prompt = build_draft_prompt(chapter_strategy, chapter_synopsis, scene_blocks)
        draft = run_stage("redraft", _request_plan_json, llm, prompt, num_beats,
                          temperature=0.45, audit=audit, stage="draft",
                          allow_flexible_count=False)
        try:
            progress_review = run_stage("progress_recheck", _review_story_progress,
                                        llm, draft, chapter_strategy, story_state, audit=audit)
        except Exception as exc:
            progress_review = {"progressed": True,
                               "summary": "重新规划已完成，跨章复核未完成。",
                               "repeated_functions": [], "missing_change": "",
                               "strategy_revision": "", "check_failed": str(exc)}
    progress_recheck_issue = None
    if progress:
        progress("正在按整章弧线审查推进、重复功能与连续性")
    review_issues = run_stage("review", _review_chapter_plan,
        llm, draft, num_beats, previous_context, wiki_history,
        str(chapter_strategy.get('desired_outcome') or chapter_strategy.get('ending_change') or ''),
        audit=audit, project_dir=project_dir,
        chapter_number=settings.get('chapter_number'), progress=progress,
        creative_request=contract_request, preserve_beat_count=fixed_count)
    if not progress_review.get("progressed"):
        progress_recheck_issue = {
            "severity": "high",
            "scope": "整章推进与场景组织",
            "problem": progress_review.get("summary") or "重新规划后仍存在重复场景功能",
            "suggestion": progress_review.get("strategy_revision") or
                          progress_review.get("missing_change") or "回到场景梗概重组整章因果",
            "evidence_verified": True,
            "evidence_state": "workflow_review",
            "citations": [],
        }
        review_issues.append(progress_recheck_issue)
        if audit:
            audit.write("progress_recheck_blocked", issue=progress_recheck_issue)
    data = draft
    substantive_issues = [item for item in review_issues
                          if str(item.get("severity") or "low").lower() in ("high", "medium")
                          and item.get("evidence_verified")]
    editorial_issues = [item for item in review_issues if item.get("severity") == "low"
                        and item.get("evidence_verified") and not item.get("check_failed")]
    if substantive_issues:
        if progress:
            progress(f"审查发现 {len(substantive_issues)} 个剧情问题、"
                     f"{len(review_issues) - len(substantive_issues)} 个编辑提醒，"
                     "正在定向重写")
            for item in review_issues:
                scope = str(item.get("scope") or "相关分幕").strip()
                severity = str(item.get("severity") or "medium").lower()
                progress(f"规划审查提醒 · {scope} · {severity}")
        try:
            synopsis_feedback = (
                "独立审查发现当前故事或场景边界存在问题。请回到场景化梗概重写，"
                "不要直接修补分幕 JSON，也不要为保留幕数新增事件。\n" +
                json.dumps(substantive_issues, ensure_ascii=False))
            rewritten_synopsis, rewritten_scenes = request_scene_synopsis(
                "synopsis_review_rewrite", chapter_strategy, synopsis_feedback)
            if not rewritten_scenes:
                raise ValueError("审查后重写的场景化梗概缺少【场景】边界")
            if fixed_count and len(rewritten_scenes) != fixed_target:
                raise ValueError(
                    f"用户要求固定 {fixed_target} 幕，但审查后梗概形成了 {len(rewritten_scenes)} 个场景")
            rewritten_count = len(rewritten_scenes)
            rewritten_prompt = build_draft_prompt(
                chapter_strategy, rewritten_synopsis, rewritten_scenes)
            rewritten_data = run_stage(
                "rewrite", _request_plan_json, llm, rewritten_prompt, rewritten_count,
                temperature=0.2, audit=audit, stage="rewrite",
                allow_flexible_count=False)
            chapter_synopsis, scene_blocks = rewritten_synopsis, rewritten_scenes
            num_beats, prompt, data = rewritten_count, rewritten_prompt, rewritten_data
        except ValueError as exc:
            if progress:
                progress(f"提醒：定向重写未通过结构检查，保留可用初稿：{exc}")
            if audit:
                audit.write("synopsis_rewrite_rejected", error=str(exc),
                            fallback="valid_draft")
            data = draft
    elif progress:
        progress("初审未发现证据充分的剧情问题，保留初稿；低风险提醒见完整日志")

    final_source = "rewrite" if data is not draft else "draft"
    validation_status = ("needs_review" if progress_recheck_issue
                         else "initial_review_only")
    all_editorial_notes = [dict(item, review_stage="initial") for item in review_issues
                          if item.get("severity") == "low" or not item.get("evidence_verified")]
    if any(item.get("check_failed") for item in review_issues):
        validation_status = "incomplete"
    if not substantive_issues and editorial_issues:
        if progress:
            progress(f"正在规范 {len(editorial_issues)} 个文字问题（一次最小修补）")
        editorial_prompt = f"""你是规划校对编辑。只修正文稿中证据明确的文字问题。
【当前规划】
{json.dumps(draft, ensure_ascii=False)}
【文字校对意见】
{json.dumps(editorial_issues, ensure_ascii=False)}
只修改意见涉及的名称、计数、称谓或错字，并同步涉及字段。不得改变剧情、幕顺序、线索、人物关系与事件结果。计数不能确认时使用不带序号的称谓。恰好保留 {num_beats} 幕，输出相同结构的完整 JSON。"""
        try:
            data = run_stage("editorial_patch", _request_plan_json, llm, editorial_prompt, num_beats,
                                      temperature=0.1, audit=audit, stage="editorial_patch")
            final_source = "editorial_patch"
            validation_status = "editorial_pending_review"
            if audit:
                audit.write("editorial_patch_applied", requested_fixes=editorial_issues)
        except Exception as exc:
            if audit:
                audit.write("editorial_patch_rejected", error_type=type(exc).__name__, error=str(exc))
            if progress:
                progress("提醒：文字修补未完成，保留初稿；详见完整日志")
    if data is not draft and final_source != "editorial_patch":
        if progress:
            progress("正在验收重写后的规划")
        acceptance = run_stage("acceptance", _validate_rewritten_plan,
            llm, draft, data, [item for item in review_issues if item.get("evidence_verified")],
            num_beats, previous_context, audit=audit, creative_request=contract_request)
        acceptance_issues = list(acceptance.get("unresolved") or []) + list(
            acceptance.get("new_issues") or [])
        editorial_notes = list(acceptance.get("editorial_notes") or [])
        all_editorial_notes.extend(dict(item, review_stage="acceptance") for item in editorial_notes
                                   if isinstance(item, dict))
        if acceptance.get("check_failed"):
            validation_status = "incomplete"
            if progress:
                progress("提醒：重写后验收调用未完成，保留结构有效的重写稿；详见完整规划日志")
        elif acceptance_issues:
            validation_status = "needs_review"
            if progress:
                progress(f"后验收发现 {len(acceptance_issues)} 个待修补问题，"
                         "正在回到连续叙事梗概重组")
                for item in acceptance_issues:
                    scope = str(item.get("scope") or "相关分幕").strip()
                    progress(f"后验收提醒 · {scope}")
            try:
                acceptance_feedback = (
                    "验收发现的是剧情组织或场景边界问题。请重写连续梗概，不要修补 JSON，"
                    "不要为保留当前幕数增加说明、复核或汇总场景；允许合并场景。\n"
                    "【当前连续梗概】\n" + chapter_synopsis + "\n"
                    "【验收未通过项】\n" + json.dumps(acceptance_issues, ensure_ascii=False))
                acceptance_synopsis, acceptance_scenes = request_scene_synopsis(
                    "acceptance_synopsis_rewrite", chapter_strategy,
                    acceptance_feedback)
                if not acceptance_scenes:
                    raise ValueError("验收回退后的场景化梗概缺少【场景】边界")
                if fixed_count and len(acceptance_scenes) != fixed_target:
                    raise ValueError(
                        f"用户要求固定 {fixed_target} 幕，但验收回退后形成了 {len(acceptance_scenes)} 个场景")
                acceptance_count = len(acceptance_scenes)
                acceptance_prompt = build_draft_prompt(
                    chapter_strategy, acceptance_synopsis, acceptance_scenes)
                acceptance_data = run_stage("acceptance_rewrite", _request_plan_json,
                    llm, acceptance_prompt, acceptance_count, temperature=0.2,
                    audit=audit, stage="acceptance_rewrite", allow_flexible_count=False)
                chapter_synopsis, scene_blocks = acceptance_synopsis, acceptance_scenes
                num_beats, prompt, data = (
                    acceptance_count, acceptance_prompt, acceptance_data)
                final_source = "acceptance_rewrite"
                validation_status = "acceptance_rewrite_pending_review"
                if audit:
                    audit.write("acceptance_synopsis_rewrite_applied",
                                fixed_issues=acceptance_issues,
                                scene_count=num_beats, editorial_notes=editorial_notes)
                if progress:
                    progress("正在最终复核验收回退后的完整规划")
                final_review = run_stage("final_review", _review_chapter_plan,
                    llm, data, num_beats, previous_context, wiki_history,
                    str(chapter_strategy.get('desired_outcome') or
                        chapter_strategy.get('ending_change') or ''), audit=audit,
                    project_dir=project_dir, chapter_number=settings.get("chapter_number"),
                    progress=progress, creative_request=contract_request,
                    preserve_beat_count=fixed_count)
                final_substantive = [item for item in final_review
                                     if item.get("severity") in {"high", "medium"}
                                     and item.get("evidence_verified")]
                all_editorial_notes.extend(dict(item, review_stage="final_review")
                    for item in final_review if item.get("severity") == "low"
                    or not item.get("evidence_verified"))
                if any(item.get("check_failed") for item in final_review):
                    validation_status = "incomplete"
                elif final_substantive:
                    validation_status = "needs_review"
                    all_editorial_notes.extend(dict(item, review_stage="final_review")
                                               for item in final_substantive)
                    if progress:
                        progress(f"最终复核仍发现 {len(final_substantive)} 个剧情问题；候选保留供人工核对")
                else:
                    validation_status = "passed"
                    if progress:
                        progress("验收回退后的最终复核通过")
            except ValueError as exc:
                if progress:
                    progress(f"提醒：验收回退未通过结构检查，保留前一版重写稿：{exc}")
                if audit:
                    audit.write("acceptance_synopsis_rewrite_rejected", error=str(exc),
                                fallback="previous_valid_candidate")
        else:
            validation_status = "passed"
            if progress:
                progress(f"重写后验收通过；另有 {len(editorial_notes)} 个低风险编辑提醒")
            if editorial_notes:
                if progress:
                    progress("正在规范后验收的文字提醒（一次最小修补）")
                editorial_prompt = f"""你是规划校对编辑，仅处理终审的文字提醒。
【当前规划】
{json.dumps(data, ensure_ascii=False)}
【终审文字提醒】
{json.dumps(editorial_notes, ensure_ascii=False)}
只改提醒涉及的文字并同步对应字段。不得增加事件或改变剧情、人物状态、线索、幕顺序；不能确认的表述使用限定范围的措辞。不为普通材料补充 new_elements，保持现有新增元素登记。保留 {num_beats} 幕，输出相同结构的完整 JSON。"""
                try:
                    data = run_stage("acceptance_editorial_patch", _request_plan_json, llm, editorial_prompt, num_beats,
                                              temperature=0.1, audit=audit, stage="acceptance_editorial_patch")
                    final_source = "acceptance_editorial_patch"
                    validation_status = "editorial_pending_review"
                    if audit:
                        audit.write("editorial_patch_applied", review_stage="acceptance",
                                    requested_fixes=editorial_notes)
                except Exception as exc:
                    if audit:
                        audit.write("editorial_patch_rejected", review_stage="acceptance", error=str(exc))
                    if progress:
                        progress("提醒：后验收文字规范未完成，保留通过剧情验收的版本和提醒")
    elif audit:
        audit.write("acceptance_skipped", reason="初审未触发有效重写")
    try:
        progress_review = run_stage("final_progress_review", _review_story_progress,
                                    llm, data, chapter_strategy, story_state, audit=audit)
        if not progress_review.get("progressed"):
            validation_status = "needs_review"
            all_editorial_notes.append({
                "scope": "跨章故事推进",
                "problem": progress_review.get("summary") or "当前候选仍与近期章节功能重复",
                "suggestion": progress_review.get("strategy_revision") or
                              progress_review.get("missing_change") or "请调整本章策略",
                "review_stage": "final_progress_review",
            })
        elif validation_status == "initial_review_only":
            validation_status = "passed"
    except Exception as exc:
        if validation_status == "initial_review_only":
            validation_status = "incomplete"
        if audit:
            audit.write("final_progress_review_incomplete",
                        error_type=type(exc).__name__, error=str(exc))
    all_editorial_notes.extend({"scope": "规划建议", "problem": note,
                                "review_stage": "structure_advisory"}
                               for note in _chapter_plan_advisories(data))
    title = _plan_title(data.get("title"), settings.get("chapter_number"))
    if audit:
        audit.write("plan_title_normalized", chapter_number=settings.get("chapter_number"),
                    model_title=data.get("title"), chapter_title=title)
    beats = _parse_beats(json.dumps(data.get("beats"), ensure_ascii=False), num_beats)
    if not title or len(beats) != num_beats:
        raise ValueError("章节规划缺少回目或分幕数量不符。")
    if audit:
        audit.write("final_plan_selected", source=final_source,
                    validation_status=validation_status,
                    review_issues_count=len(review_issues),
                    editorial_notes=all_editorial_notes, plan=data)
    return {"chapter_title": title, "beats": beats,
            "chapter_synopsis": chapter_synopsis,
            "chapter_strategy": chapter_strategy,
            "progress_review": progress_review,
            "planning_review": {"status": validation_status, "source": final_source,
                                "editorial_notes": all_editorial_notes,
                                "progress_summary": progress_review.get("summary", "")}}


@observe('planning.revise')
def revise_chapter_plan(settings: dict, llm: ContinuationLLM, num_beats: int,
                        issues: str, previous_context: str = "",
                        wiki_history: str = "",
                        progress: Callable[[str], None] | None = None, audit=None,
                        revision_scope: str = "local", project_dir: str | None = None) -> dict:
    """按用户指出的问题定向修订现有规划，不直接覆盖已保存计划。"""
    settings = {**settings, '_planning_mode':'revision'}
    current_beats = settings.get("beats") or []
    if not current_beats:
        raise ValueError("当前章节还没有分幕规划，请先生成第一版规划。")
    issues = str(issues or "").strip()
    if not issues:
        raise ValueError("请先填写需要修改的问题点。")
    if revision_scope in {"structural", "regenerate"}:
        # 整章重构也统一产出连续章节梗概，不再回到固定分幕工作流。
        revision_scope = "local"
        settings["planning_output_mode"] = "synopsis"
        if progress:
            progress("正在放弃旧分幕结构，重新生成连续章节梗概")
    if revision_scope != "local":
        raise ValueError("分幕修订范围无效")
    if settings.get("planning_output_mode", "synopsis") == "synopsis":
        intent_prompt = f"""从旧规划中提取仍值得参考的高层故事意图。
只保留本章核心变化、人物关系方向、必须出现的后果和未解决问题。
旧规划中的地点、时间、人物组合、对白、道具、场景顺序和具体动作全部视为可替换内容，
除非用户问题明确要求保留，否则不要提取。只返回 JSON，不要解释。
{{"chapter_goal":"","character_arcs":[],"required_consequences":[],"open_questions":[]}}
【旧规划】{json.dumps(current_beats, ensure_ascii=False)}
【用户问题】{issues[:5000]}"""
        intent_raw = llm.complete(intent_prompt, system="你只负责提炼旧规划的高层意图。",
                                  temperature=0.1, num_predict=1400, disable_thinking=True)
        intent_match = re.search(r"\{.*\}", intent_raw or "", flags=re.DOTALL)
        try:
            old_intent = json.loads(intent_match.group(0)) if intent_match else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            old_intent = {}
        state_prompt = f"""从章节目标、近期上下文和旧规划中提取本章实际涉及人物的最近确认状态。
只返回 JSON 数组，每项包含 character、location、time、known、constraints、confidence、evidence。
没有证据的字段留空，不要猜测，不要安排新事件。
【章节目标】{settings.get('chapter_brief') or ''}
【近期上下文】{previous_context[:7500]}
【旧规划提炼出的高层意图】{json.dumps(old_intent, ensure_ascii=False)}"""
        state_raw = llm.complete(state_prompt, system="你只负责提取人物连续性状态。",
                                 temperature=0.1, num_predict=1800, disable_thinking=True)
        state_match = re.search(r"\[.*\]", state_raw or "", flags=re.DOTALL)
        try:
            character_states = json.loads(state_match.group(0)) if state_match else []
        except (TypeError, ValueError, json.JSONDecodeError):
            character_states = []
        filter_prompt = f"""请根据人物最近确认状态，重新筛选旧规划提炼出的高层意图。
保留仍然适合本章的故事方向和具体细节，删除与人物地点、时间、已知信息或行动限制冲突的内容。
无法确认的内容不要写入可直接采用的内容。不要输出可信度、状态、分类或筛选标记，也不要解释筛选过程。
只返回 JSON，字段为 chapter_direction、usable_details、open_questions。
【人物最近确认状态】{json.dumps(character_states, ensure_ascii=False)}
【旧规划提炼】{json.dumps(old_intent, ensure_ascii=False)}"""
        filtered_raw = llm.complete(filter_prompt, system="你只负责核对规划意图与人物状态。",
                                    temperature=0.1, num_predict=1600, disable_thinking=True)
        filtered_match = re.search(r"\{.*\}", filtered_raw or "", flags=re.DOTALL)
        try:
            filtered_intent = json.loads(filtered_match.group(0)) if filtered_match else old_intent
        except (TypeError, ValueError, json.JSONDecodeError):
            filtered_intent = old_intent
        prompt = f"""你是长篇小说编辑。请根据上一章结尾、当前章节目标、旧规划和用户问题，
输出一份连续章节梗概。先遵守【本章人物最近确认状态】，再安排事件。旧分幕只提供事件意图，
其中的地点、时间、人物在场和信息权限都必须重新核对，和人物状态冲突时删除旧地点，不得折中保留。
不要保留固定幕数，不要输出场景编号、地点字段或幕字段。
按自然场景或因果转折分成 3 至 6 个段落，段落之间空一行，每段只承担一个连续动作或关系变化，
不要把整章写成一个长段落。
【本章人物最近确认状态】
{json.dumps(character_states, ensure_ascii=False)}
人物状态优先于旧规划。每段先保持人物所在地稳定，再推进动作。人物只能看到、听到或被明确告知自己能够接触的信息；
不同地点的人物线必须分段，不得让不在场人物直接观察另一地点的行为。人物移动可以发生，但必须写出最短的行动或消息过渡。
人物状态只用于约束地点、时间和信息权限，不得替代或改变本章目标。必须优先落实本章目标和用户明确要求，
并让人物状态服务于这条主线；校园日常、家庭日常或其他支线只能在推动主线时保留。
梗概要说明起点、主要因果链、关键选择、地点和时间的自然关系，以及章末变化。只使用已有事实，
不确定处保留不确定，不要补造日期、移动路线或新谜团。输出 JSON：
{{"title":"回目","chapter_synopsis":"连续章节梗概","chapter_brief":"本章目标"}}
【用户问题】{issues[:5000]}
【根据人物状态筛选后的旧规划参考内容】{json.dumps(filtered_intent, ensure_ascii=False)}
【近期上下文】{previous_context[:7500]}
【本章目标】{settings.get('chapter_brief') or '承接上一章并产生明确变化'}"""
        raw = llm.complete(prompt, system="你只负责连续章节梗概规划并输出 JSON。",
                           temperature=0.3, num_predict=2600, disable_thinking=True)
        data = _first_json_object(raw)
        synopsis = str(data.get("chapter_synopsis") or data.get("chapter_brief") or "").strip()
        if not synopsis:
            raise ValueError("模型未返回有效的连续章节梗概")
        continuity_prompt = f"""请把下面的连续章节梗概理解为一组连续的叙事状态变化。
对每个自然段判断当前人物和局面如何变化，以及下一段是否能从上一段结束状态自然开始。
如果某段无法自然推出，请在不改变本章主线和合理细节的前提下做最小改写。
保留能够服务故事的具体细节，删除或调整无法成立的连接，不补造精确日期、路线或解释性背景。
只输出修订后的连续章节梗概，不要输出检查列表、标签或说明。段落之间空一行。
【人物最近确认状态】{json.dumps(character_states, ensure_ascii=False)}
【本章目标】{settings.get('chapter_brief') or '承接上一章并产生明确变化'}
【连续章节梗概】
{synopsis}"""
        reviewed_synopsis = llm.complete(
            continuity_prompt, system="你只负责复核叙事状态是否连续，并进行最小修订。",
            temperature=0.2, num_predict=3000, disable_thinking=True)
        if reviewed_synopsis and reviewed_synopsis.strip():
            synopsis = reviewed_synopsis.strip()
        title = _plan_title(data.get("title"), settings.get("chapter_number"))
        return {"chapter_title": title, "beats": [], "chapter_synopsis": synopsis,
                "chapter_brief": str(data.get("chapter_brief") or synopsis).strip(),
                "planning_review": {"status": "needs_review", "source": "synopsis_revision"},
                "continuity_review": {"status": "unchecked"}}
    current = {
        "title": str(settings.get("chapter_title") or "").strip(),
        "beats": current_beats,
    }
    from core.agent_skill import skill_guidance
    guidance = skill_guidance("chapter-planning", "repair", audit, "user_plan_revision")
    prompt = f"""{guidance}

程序指定目标为第 {settings.get('chapter_number', '')} 章；title 只输出回目文字，不含章号。

这是一项定向修订，不是从零规划：保留未受影响的人物线、有效线索和故事基础。用户要求改善节奏、趣味或波折时，可以改变必要幕的实际事件、阻力、人物选择或结果，不能仅更换回目、幕名或形容词，也不能以保留原稿为由拒绝实质调整。若调整一幕影响后续幕，必须同步修正其时间、人物已知信息和结尾状态。仅要求改名称或文字时，不额外改变剧情。

用户问题点和当前章要求决定创作目标；上一章正文决定既有事实。讨论建议、旧规划或要求里的历史概括不能覆盖正文，除非用户明确要求改写历史。
【用户指出的问题点】
{issues[:5000]}
【当前规划】
{json.dumps(current, ensure_ascii=False)}
【全书背景】
{settings.get('background', '')}
【全书附加规则】
{settings.get('extra_requirements', '')}
【近期连续性上下文】
{previous_context[:7500] or '（未提供）'}
【最近 Wiki 原文依据】
{wiki_history[:2200] or '（未提供）'}
【本章目标】
{settings.get('chapter_brief', '') or '承接上一章，自然推进情节'}
{planning_input_prompt(settings)}

修订规则：
1. 按完整目标解决用户指出的问题，不把举例或备选拆成必须同时满足的指令；问题之间冲突时，优先保证原文事实、时间线和人物信息权限。
2. 不得删除未被问题影响的重要情节，也不得借修订引入另一套无关剧情。
3. 第一幕须与上一章保持可解释的时间线或事件连续性，允许自然切换人物线；通常聚焦一至两条主要人物线，必要时可增加视角。
4. 先保证整章具有欲望或压力、至少一次关键选择或行动及可感后果。各幕只须有可解释的叙事作用，不得用不同措辞重复同一功能；反应、过渡、气氛、伏笔幕可以没有独立代价或重大变化，不得为填字段制造虚假冲突。
5. 允许保留或调整原规划中的新增元素，通常聚焦一个，但不以数量限制合理创作；普通线索材料放入 new_facts 即可。
6. 自检完整目标和修改牵动的逻辑：人物信息与物件先取得后使用，推测不直接升级为事实，线索并置不等于因果确认。直接替换原有内容，同步相关幕和状态，不追加重复的新旧说明。desc 只写场景事件，不复制旧稿中已知信息、新增信息和结尾状态的附注；这些内容在对应结构字段更新。不要输出自检报告或修改说明。
7. 动态上下文中已经完成的内容不得原样重演；章末状态是修订起点，若发生变化必须保留自然过程。若分幕记录与正文摘要冲突，以正文摘要和正文结尾为准。
8. 根据上一章结尾状态承接事件顺序；倒叙或并行场景须明确说明，无法确定日期时使用自然的相对时间。只有日期参与证据、期限或行动时才写具体日期和钟点，不为每幕补充时间刻度。情绪未解决不等于既有信息尚未告知，不得把新态度写成首次获知。

输出严格 JSON 对象：
{{"title":"本章回目","beats":[{{"num":"一","name":"幕名","beat_type":"dramatic / reaction / transition / atmosphere / setup / payoff","pov":"本幕视角人物","time":"相对上一幕的时间","location":"地点","thread":"故事线","goal":"即时意图或空","obstacle":"实际阻力或空","choice":"有分量的选择或空","cost":"实际代价或空","change":"本幕变化或空","known_before":["本幕开始前视角人物已知的信息"],"new_facts":["本幕获得的新信息"],"new_elements":[{{"name":"新增元素名","type":"简短类别","source_or_entry":"如何自然进入当前剧情","future_use":"后续用途"}}],"desc":"本幕具体事件","end_state":"幕末状态与未完成线索"}}]}}。
没有主要新增元素的幕输出 "new_elements":[]；恰好 {num_beats} 幕。只输出 JSON。"""
    data = None
    parse_error = None
    from core.plan_revision_check import check_revision
    original_plan = {'chapter_title':current['title'],'beats':current_beats}
    candidate = None
    acceptance = None
    # Initial revision plus at most two bounded repairs. The second repair is
    # especially useful when requirement acceptance prompted a good content
    # change but that repair introduced a deterministic schema/shape error.
    # Semantic timeline ordering belongs to the model acceptance judgment,
    # not date-token sorting here. Each repair receives the
    # exact latest validation findings and starts from the latest valid
    # candidate, never silently from the saved draft.
    max_generation_attempts = 3
    for attempt in range(max_generation_attempts):
        data = None
        repair_prompt = prompt
        repair_source = ({'title':candidate['chapter_title'], 'beats':candidate['beats']}
                         if candidate else None)
        if attempt and repair_source:
            repair_current = repair_source
            repair_prompt = prompt.replace(json.dumps(current, ensure_ascii=False),
                                           json.dumps(repair_current, ensure_ascii=False), 1)
            if audit:
                audit.write('plan_repair_baseline', attempt=attempt+1,
                            source='previous_candidate',
                            candidate=repair_current)
        request = prompt if attempt == 0 else (
            "上次修订未落实要求或未通过结构检查：" +
            "；".join(parse_error or ["JSON 无效"]) +
            "。在下面最新候选上补修，保留已经落实的修改，不从最初稿重写。"
            "压缩重复说明，修正后直接输出完整 JSON。\n\n" + repair_prompt)
        if audit:
            audit.write("model_request", stage="user_plan_revision", attempt=attempt + 1, prompt=request)
        if progress:
            progress('正在按用户问题修订分幕' if attempt == 0 else
                     f'正在按验收结果定向补修（第 {attempt}/{max_generation_attempts - 1} 次）')
        configured_budget = int(getattr(llm, "cfg", {}).get("max_tokens", 4096) or 4096)
        output_budget = min(configured_budget, max(4096, num_beats * 720))
        raw = llm.complete(
            request, system="你是小说结构编辑，只输出 JSON，不输出思考过程。",
            temperature=0.3 if attempt == 0 else 0.1,
            num_predict=output_budget, disable_thinking=True)
        if audit:
            audit.write("model_response", stage="user_plan_revision", attempt=attempt + 1,
                        response_chars=len(raw or ''), output_budget=output_budget,
                        response_diagnostics=getattr(llm, 'last_response_diagnostics', {}),
                        raw_response=raw)
        try:
            data = _first_json_object(raw)
            raw_beats = data.get('beats') if isinstance(data, dict) else None
            actual_count = len(raw_beats) if isinstance(raw_beats, list) else 0
            # A complete, structurally valid plan with a different beat count is
            # a creative alternative, not a broken response. Preserve it and let
            # the user choose whether to keep it or ask the model to consolidate.
            if actual_count and actual_count != num_beats:
                shape_issues = _chapter_plan_issues(data, actual_count, previous_context)
                if not shape_issues:
                    title = _plan_title(data.get('title'), settings.get('chapter_number'))
                    beats = _parse_beats(json.dumps(raw_beats, ensure_ascii=False), actual_count)
                    review = {
                        'status': 'shape_choice', 'source': 'user_revision',
                        'summary': (f'模型生成了完整的 {actual_count} 幕候选稿；原规划为 {num_beats} 幕。'
                                    f'请决定保持 {actual_count} 幕，或让模型合并为 {num_beats} 幕。'),
                        'requirements': issues[:5000], 'generation_attempts': attempt + 1,
                        'requested_beat_count': num_beats, 'actual_beat_count': actual_count,
                        'editorial_notes': [],
                    }
                    if progress:
                        progress(f'模型生成了 {actual_count} 幕，等待选择保持或合并为 {num_beats} 幕')
                    if audit:
                        audit.write('plan_shape_choice', requested_beat_count=num_beats,
                                    actual_beat_count=actual_count, chapter_title=title)
                    return {'chapter_title': title, 'beats': beats,
                            'chapter_strategy': settings.get('chapter_strategy') or {},
                            'progress_review': settings.get('progress_review') or {},
                            'planning_review': review,
                            'log_path': str(getattr(audit, 'path', '')) if audit else ''}
            parse_error = _chapter_plan_issues(data, num_beats, previous_context)
            if not parse_error:
                title = _plan_title(data.get('title'),settings.get('chapter_number'))
                beats = _parse_beats(json.dumps(data.get('beats'),ensure_ascii=False),num_beats)
                if not title or len(beats)!=num_beats:
                    raise ValueError('修订后的章节规划缺少回目或分幕数量不符。')
                candidate = {'chapter_title':title,'beats':beats}
                if progress: progress('正在对比实际变化并验收用户修订要求')
                acceptance = check_revision(original_plan,candidate,issues[:5000],llm,
                    _first_json_object,previous_context,audit,attempt+1)
                if acceptance['status'] in ('passed','incomplete'): break
                parse_error = [f"{n['scope']}：{n['problem']}；补修：{n['suggestion']}"
                               for n in acceptance['unresolved']]
                if progress:
                    progress('要求尚未落实：'+ '；'.join(n['problem'] for n in acceptance['unresolved'])[:500])
                # One semantic repair is enough: repeatedly asking the same
                # judge/model pair to satisfy an unmet creative requirement is
                # unlikely to add value. Reserve the third generation only for
                # deterministic JSON/schema errors introduced by that repair.
                if attempt >= 1: break
            data = None
        except ValueError as exc:
            data = None
            stripped = str(raw or '').rstrip()
            parse_error = ["模型输出在完整 JSON 结束前被截断"
                           if stripped and not stripped.endswith('}') else str(exc)]
    if candidate is None:
        raise ValueError("章节规划修订未通过：" +
                         "；".join(parse_error or ["模型未返回章节规划 JSON"]))
    if data is None:
        acceptance = {'status':'incomplete','summary':'补修结构检查失败，保留前一版候选供核对。',
                      'unresolved':[{'scope':'补修','problem':'；'.join(parse_error or []),'suggestion':'重新修订'}]}
    review = {**(acceptance or {}),'source':'user_revision','requirements':issues[:5000],
              'generation_attempts':attempt+1,'editorial_notes':[]}
    chapter_strategy = settings.get('chapter_strategy') or {}
    progress_review = settings.get('progress_review') or {}
    if chapter_strategy and project_dir:
        try:
            from core.story_state import load_story_state
            progress_review = _review_story_progress(
                llm, {'title': candidate['chapter_title'], 'beats': candidate['beats']},
                chapter_strategy, load_story_state(project_dir), audit=audit)
            if not progress_review.get('progressed'):
                review['status'] = 'needs_review'
                review.setdefault('unresolved', []).append({
                    'scope': '跨章故事推进',
                    'problem': progress_review.get('summary') or '修订后仍与近期章节功能重复',
                    'suggestion': progress_review.get('strategy_revision') or
                                  progress_review.get('missing_change') or '改用整章重构',
                })
        except Exception as exc:
            if audit:
                audit.write('revision_progress_review_incomplete',
                            error_type=type(exc).__name__, error=str(exc))
    if progress:
        progress('分幕修订要求验收通过；候选已生成，保存后生效' if review.get('status')=='passed'
                 else '分幕候选已生成，但要求验收未通过或未完成，请核对后再保存')
    if audit:
        audit.write('planning_input_layers', **planning_inputs({**settings, '_planning_request':issues}))
        audit.write('user_plan_revision_result',planning_review=review,
                    chapter_title=candidate['chapter_title'])
    return {**candidate, 'chapter_strategy': chapter_strategy,
            'progress_review': progress_review, 'planning_review':review,
            'log_path':str(getattr(audit,'path','')) if audit else ''}


def _plan_title(value, chapter_number=None):
    """回目仅保留标题文字，兼容模型仍输出旧编号的情况。"""
    title = str(value or "").strip()
    if not title:
        return title
    title = re.sub(r"^第\s*[\d零〇一二三四五六七八九十百千万两]+\s*[章回节]\s*[：:·.、—-]*\s*", "", title)
    title = re.sub(r"^chapter\s+\d+\s*[:.\-–—]*\s*", "", title, flags=re.IGNORECASE).strip()
    if not title:
        raise ValueError("章节规划缺少回目文字")
    return title


def _chapter_plan_issues(data: dict, num_beats: int, previous_context: str) -> list[str]:
    """对模型规划做轻量结构检查，失败时交给模型重写一次。"""
    issues = []
    beats = data.get("beats") if isinstance(data, dict) else None
    if not isinstance(beats, list) or len(beats) != num_beats:
        return [f"必须恰好输出 {num_beats} 幕"]
    if not str(data.get("title") or "").strip():
        issues.append("章节规划缺少回目文字")
    required = ("num", "name", "pov", "time", "location", "desc", "end_state")
    for index, beat in enumerate(beats, 1):
        if not isinstance(beat, dict):
            issues.append(f"第 {index} 幕不是对象")
            continue
        missing = [key for key in required
                   if key not in beat or not str(beat.get(key) or "").strip()]
        if beat.get("desc") and (not isinstance(beat["desc"], str) or not beat["desc"].strip()):
            issues.append(f"第 {index} 幕 desc 必须是有效文本")
        for key in ("known_before", "new_facts", "new_elements"):
            if key in beat and not isinstance(beat[key], list):
                issues.append(f"第 {index} 幕字段 {key} 必须是数组")
        if missing:
            issues.append(f"第 {index} 幕缺少字段：{','.join(missing)}")
        elements = beat.get("new_elements")
        for element in elements if isinstance(elements, list) else []:
            if not isinstance(element, dict):
                issues.append(f"第 {index} 幕新增元素不是对象")
                continue
    return issues


def _chapter_plan_advisories(data):
    """创作建议不参与结构失败与自动重试。"""
    notes, povs, elements = [], set(), []
    for index, beat in enumerate(data.get("beats") or [], 1):
        if not isinstance(beat, dict):
            continue
        if beat.get("pov"):
            povs.add(str(beat["pov"]))
        for key in ("pov", "time", "location", "end_state"):
            if not beat.get(key):
                notes.append(f"第{index}幕未说明{key}，按需补充")
        if isinstance(beat.get("new_elements"), list):
            elements.extend(beat["new_elements"])
    if len(povs) > 2:
        notes.append("视角多于两个，请留意叙事聚焦；不阻止生成")
    if len(elements) > 1:
        notes.append("登记的主要新增元素多于一个，请区分主要设定与普通线索；不阻止生成")
    return notes


def _parse_beats(raw: str, num_beats: int) -> list:
    """从模型输出里尽量解析出分幕 JSON。"""
    text = re.sub(r"```(?:json)?", "", raw or "").strip()
    match = re.search(r"\[.*\]", text, flags=re.DOTALL)
    if not match:
        raise ValueError("模型未返回可解析的分幕 JSON，请重试或手动填写。")
    data = json.loads(match.group(0))
    if not isinstance(data, list):
        raise ValueError("分幕 JSON 不是数组。")

    numerals = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
                "十一", "十二"]
    beats = []
    for i, item in enumerate(data[:num_beats]):
        if not isinstance(item, dict):
            continue
        beats.append({
            "num": str(item.get("num") or (numerals[i] if i < len(numerals) else i + 1)),
            "name": str(item.get("name", "")).strip(),
            "desc": _format_planned_beat(item),
        })
    if not beats:
        raise ValueError("分幕 JSON 为空。")
    return beats


def _format_planned_beat(item: dict) -> str:
    """把结构化规划压成现有 UI 可编辑、正文生成可读取的一行幕描述。"""
    meta = []
    for key, label in (("pov", "视角"), ("time", "时间"), ("location", "地点")):
        value = str(item.get(key) or "").strip()
        if value:
            meta.append(f"{label}：{value}")
    desc = str(item.get("desc") or "").strip()
    # The model sometimes copies the rendered heading into desc while also
    # returning its structured fields. Rendering must not add it a second time.
    if meta:
        canonical = re.sub(r'\s+', '', '｜'.join(meta))
        while (heading := re.match(r'^【([^】]*)】\s*', desc)):
            if re.sub(r'\s+', '', heading.group(1)) != canonical:
                break
            desc = desc[heading.end():].lstrip()
    known = item.get("known_before") if isinstance(item.get("known_before"), list) else []
    new_facts = item.get("new_facts") if isinstance(item.get("new_facts"), list) else []
    new_elements = item.get("new_elements") if isinstance(item.get("new_elements"), list) else []
    end_state = str(item.get("end_state") or "").strip()
    parts = [f"【{'｜'.join(meta)}】" if meta else "", desc]
    if known:
        parts.append("已知信息：" + "；".join(str(value) for value in known if str(value).strip()))
    if new_facts:
        parts.append("新增信息：" + "；".join(str(value) for value in new_facts if str(value).strip()))
    if new_elements:
        formatted = []
        for element in new_elements:
            if not isinstance(element, dict):
                continue
            formatted.append(
                f"{element.get('name', '')}（{element.get('type', '')}；"
                f"出场：{element.get('source_or_entry', '')}；后续：{element.get('future_use', '')}）")
        if formatted:
            parts.append("主要新增元素：" + "；".join(formatted))
    if end_state:
        parts.append("结尾状态：" + end_state)
    return " ".join(part for part in parts if part)
