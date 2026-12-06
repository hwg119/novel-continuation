"""Check a planning candidate against the saved chapters it follows."""
import hashlib
from pathlib import Path

from core.project_manager import list_chapter_files


def plan_candidate_text(plan, use_beats):
    parts = [str(plan.get(key) or "").strip()
             for key in ("chapter_brief", "chapter_requirements")]
    if use_beats:
        for index, beat in enumerate(plan.get("beats") or [], 1):
            if isinstance(beat, dict):
                name = str(beat.get("name") or "").strip()
                description = str(beat.get("desc") or "").strip()
                parts.append(f"第 {index} 幕 {name}：{description}")
    return "\n".join(filter(None, parts))


def history_fingerprint(project_dir, chapter_number):
    digest = hashlib.sha256()
    for number, _, filename in list_chapter_files(project_dir):
        if number >= chapter_number:
            break
        digest.update(f"{number}:".encode())
        digest.update(hashlib.sha256(Path(filename).read_bytes()).digest())
    return digest.hexdigest()


def plan_continuity_status(project_dir, chapter_number, plan, use_beats):
    review = plan.get("continuity_review") or {}
    if not isinstance(review, dict) or review.get("use_beats") is not use_beats:
        return "unchecked"
    if review.get("history") != history_fingerprint(project_dir, chapter_number):
        return "stale"
    text = plan_candidate_text(plan, use_beats)
    if review.get("candidate") != hashlib.sha256(text.encode()).hexdigest():
        return "unchecked"
    return review.get("status") or "unchecked"


def check_plan_candidate(project_dir, chapter_number, plan, use_beats, llm, history, progress):
    from core.story_review import review_generation_continuity

    text = plan_candidate_text(plan, use_beats)
    review = {"chapter": chapter_number, "use_beats": use_beats, "history": history,
              "candidate": hashlib.sha256(text.encode()).hexdigest(), "issues": []}
    try:
        if history != history_fingerprint(project_dir, chapter_number):
            return {**review, "status": "stale", "message": "承接正文已变化，请重新检查规划。"}
        _, issues = review_generation_continuity(project_dir, chapter_number, text, llm, progress)
        if history != history_fingerprint(project_dir, chapter_number):
            return {**review, "status": "stale", "message": "承接正文已变化，请重新检查规划。"}
    except Exception:
        return {**review, "status": "incomplete", "message": "连续性检查未完成，请人工核对或重新生成。"}
    return {**review, "status": "needs_review" if issues else "passed", "issues": issues}
