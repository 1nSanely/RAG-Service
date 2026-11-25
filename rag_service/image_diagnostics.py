import re
import unicodedata
from collections import Counter


DISPLAY_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
ANSWER_IMAGE_LIMIT = 3
ANSWER_IMAGE_MAX_BYTES = 5 * 1024 * 1024
DISPLAY_DROP_LABELS = {
    "unsupported_display_format": "格式暂不支持展示",
    "asset_missing": "原图文件缺失或为空",
    "asset_unavailable": "原图暂时无法读取",
    "exceeds_max_bytes": f"图片超过 {ANSWER_IMAGE_MAX_BYTES // (1024 * 1024)} MiB",
    "exceeds_answer_image_limit": f"超出单次核验 {ANSWER_IMAGE_LIMIT} 张的上限",
    "verification_unavailable": "原图的核验未完成",
}
ABNORMAL_STATUSES = ("failed", "low_quality", "limit_reached", "unsupported_image", "not_configured")
RETRYABLE_STATUSES = frozenset({"failed", "low_quality", "not_configured", "limit_reached"})
SOURCE_FACTS = ("blank_or_solid", "blurry_or_unreadable")
CONFIGURATION_ERRORS = frozenset({"VISION_AUTH_FAILED", "VISION_QUOTA_EXHAUSTED", "VISION_MODEL_NOT_FOUND"})
ERRORS = {
    "VISION_TIMEOUT": ("识别超时", "视觉理解模型请求超时，请稍后重试。"),
    "VISION_RATE_LIMITED": ("模型限流", "视觉理解模型请求受限，请稍后重试。"),
    "VISION_UPSTREAM_ERROR": ("模型服务异常", "视觉理解模型服务异常，可在恢复后重试。"),
    "VISION_CONNECTION_ERROR": ("模型连接失败", "无法连接视觉理解模型，可在网络恢复后重试。"),
    "VISION_INVALID_RESPONSE": ("模型响应格式异常", "视觉理解模型返回的内容不完整或格式异常，请重试。"),
    "VISION_AUTH_FAILED": ("模型认证失败", "视觉模型认证失败，修复凭据后可重试。"),
    "VISION_QUOTA_EXHAUSTED": ("模型额度不足", "视觉模型额度不足，恢复额度后可重试。"),
    "VISION_MODEL_NOT_FOUND": ("模型配置不可用", "视觉模型或接口不存在，修复配置后可重试。"),
    "VISION_EMPTY_OUTPUT": ("模型返回空内容", "视觉模型未返回有效文字或图像描述，可重试。"),
    "VISION_LIMIT_REACHED": ("超出单文档识别上限", "超过单文档视觉处理上限，可单独重试此图。"),
    "VISION_NOT_CONFIGURED": ("视觉模型未配置", "视觉模型尚未配置，配置后可重试。"),
    "IMAGE_DECODE_FAILED": ("图片无法解码", "图片内容无法解码，可查看原文件。"),
    "UNSUPPORTED_DISPLAY_FORMAT": ("图片格式无法展示", "此图片格式无法转换为浏览器可展示的格式，可查看原文件。"),
    "IMAGE_ASSET_NOT_FOUND": ("图片资产缺失", "图片资产不存在，可查看原文件。"),
    "IMAGE_ASSET_UNAVAILABLE": ("图片暂时无法读取", "图片资产暂时无法读取，请稍后查看原文。"),
}
SEARCH_ERROR_LABELS = {
    **dict.fromkeys(CONFIGURATION_ERRORS, "视觉模型配置或额度异常"),
    "VISION_RATE_LIMITED": "模型请求限流",
    "VISION_EMPTY_OUTPUT": "模型输出为空",
    "VISION_INVALID_RESPONSE": "模型返回格式异常",
    "VISION_UPSTREAM_ERROR": "视觉模型服务异常",
    "VISION_CONNECTION_ERROR": "视觉模型服务异常",
    "IMAGE_DECODE_FAILED": "图片损坏或格式不支持",
    "UNSUPPORTED_DISPLAY_FORMAT": "图片损坏或格式不支持",
    "VISION_NOT_CONFIGURED": "未配置视觉识别模型",
}


def has_effective_content(text: str | None) -> bool:
    return any(unicodedata.category(char)[0] not in {"Z", "P", "C"} for char in (text or ""))


def description_error(code: str, *, retryable: bool, message: str | None = None,
                      upstream_status: int | None = None) -> dict:
    return {"code": code, "message": message or ERRORS[code][1], "retryable": retryable,
            "upstream_status": upstream_status}


def image_diagnostic(element: dict, *, full_caption: bool = False) -> dict:
    provenance = element["provenance"]
    error = provenance.get("description_error") or {}
    payload = element["payload"]
    caption = payload.get("vlm_caption") or ""
    return {"element_id": element["id"], "asset_id": payload["asset_id"], "image_uri": payload["image_uri"],
            "status": provenance["description_status"], "error_code": error.get("code"),
            "error_message": error.get("message"), "retryable": bool(error.get("retryable")),
            "source_fact": provenance.get("source_fact", "normal"),
            "display_supported": provenance.get("display_supported", True), "locations": element["locations"],
            "vlm_caption": caption if full_caption else caption[:240]}


def summarize_images(records) -> dict:
    counts = dict.fromkeys(("total", "completed", "abnormal", *ABNORMAL_STATUSES), 0)
    facts = dict.fromkeys(SOURCE_FACTS, 0)
    for record in records:
        count = record.get("count", 1)
        status = record["status"]
        counts["total"] += count
        counts[status] += count
        if status in ABNORMAL_STATUSES:
            counts["abnormal"] += count
        if record["source_fact"] in facts:
            facts[record["source_fact"]] += count
    return {**counts, "source_facts": facts}


def summarize_matched_images(groups: list[dict], document_count: int) -> dict:
    counts = summarize_images(groups)
    documents = {}
    error_codes = Counter()
    completed_normal = 0
    for group in groups:
        document_id = group["document_id"]
        document = documents.setdefault(document_id, {"document_id": document_id, "filename": group["filename"],
                                                       "total_images": 0, "abnormal_total": 0})
        count = group["count"]
        document["total_images"] += count
        if group["status"] != "completed":
            document["abnormal_total"] += count
            if group["error_code"]:
                error_codes[group["error_code"]] += count
        elif group["source_fact"] == "normal":
            completed_normal += count
    return {"document_count": document_count,
            "documents_with_abnormal_images": [item for item in documents.values() if item["abnormal_total"]],
            "total_images": counts["total"], "completed_normal": completed_normal, "abnormal_total": counts["abnormal"],
            "abnormal_by_code": dict(error_codes), "source_facts": counts["source_facts"]}


def explain_missing_images(pipeline: dict, matched: dict, knowledge_base: dict, *, scope: str,
                           top_k: int) -> tuple[str, str]:
    error_labels = Counter()
    for code, count in matched["abnormal_by_code"].items():
        label = SEARCH_ERROR_LABELS.get(code) or ERRORS.get(code, ("图片处理异常",))[0]
        error_labels[label] += count
    reasons = "、".join(f"{count} 张{label}" for label, count in error_labels.items())
    abnormal = ""
    if matched["abnormal_total"]:
        detail = f"（{reasons}）" if reasons else ""
        abnormal = f"{matched['abnormal_total']} 张图片在入库时处理异常{detail}"
    source_facts = "、".join(f"{matched['source_facts'][fact]} 张原图本身{label}" for fact, label in (
        ("blank_or_solid", "是纯色或空白图"), ("blurry_or_unreadable", "模糊"),
    ) if matched["source_facts"][fact])

    checked = pipeline["checked_by_verification"]
    dropped = pipeline["dropped_at_display"]
    outside = pipeline["candidate_images_outside_topk"]
    if checked and pipeline["rejected_by_verification"] == checked:
        code = "IMAGES_REJECTED_BY_VERIFICATION"
        summary = f"核验模型看过 {checked} 张候选原图，未确认有画面符合当前问题，可打开原文核对。"
    elif dropped["total"]:
        code = "IMAGES_DROPPED_AT_DISPLAY"
        reasons = "、".join(f"{dropped[key]} 张{label}" for key, label in DISPLAY_DROP_LABELS.items() if dropped[key])
        summary = f"命中的图片中有 {dropped['total']} 张受展示或核验限制（{reasons}），可打开原文查看。"
    elif outside:
        code = "IMAGES_FILTERED_BY_RERANK"
        summary = (f"有 {outside} 个图片候选未进入前 {top_k} 条（最高排第 {pipeline['best_candidate_image_rank']} 位），"
                   "可调大返回数量，或只筛选图片重新检索。")
    elif abnormal:
        summary = f"{scope}有 {matched['total_images']} 张图片，其中 {abnormal}，可在文档管理查看明细和可重试项。"
        if source_facts:
            summary += f"另有 {source_facts}，可打开原文查看。"
        return "IMAGES_DEGRADED_AT_INGESTION", summary
    elif source_facts:
        return "IMAGES_SOURCE_QUALITY_LIMITED", f"{scope}有 {matched['total_images']} 张图片，其中 {source_facts}，可打开原文查看。"
    elif matched["completed_normal"]:
        return "IMAGES_EXIST_BUT_NOT_RETRIEVED", (
            f"{scope}有 {matched['completed_normal']} 张已完成识别的图片，本次检索未返回匹配原图，可换词检索或查看原文。"
        )
    elif knowledge_base["total_images"]:
        prefix = "本次命中的文档未记录到图片。" if matched["document_count"] else "本次检索未命中相关资料。"
        kb_abnormal = knowledge_base["abnormal_total"]
        status = f"其中 {kb_abnormal} 张存在入库异常" if kb_abnormal else "均已完成处理"
        return "NO_IMAGES_IN_MATCHED_DOCS", f"{prefix}当前知识库有 {knowledge_base['total_images']} 张已提取的图片，{status}。"
    else:
        return "NO_IMAGES_IN_KB", "当前知识库已发布的文档中未提取到图片。"

    if abnormal or source_facts:
        additional = "，另有 ".join(part for part in (abnormal, source_facts) if part)
        summary += f"{scope}还记录有 {additional}。"
    return code, summary


def update_image_summary(snapshot: dict) -> None:
    by_asset = {}
    for element in snapshot["elements"]:
        if element["type"] == "image":
            record = image_diagnostic(element)
            by_asset.setdefault(record["asset_id"], record)
    summary = summarize_images(by_asset.values())
    snapshot["counts"]["image_vision"] = summary
    warnings = [warning.replace("，图片 OCR 和 VLM 描述待配置。", "。") for warning in snapshot["warnings"] if not (
        warning.startswith(("图片入库异常 ", "视觉模型尚未配置，图像内容检索依赖已有替代文字"))
        or re.fullmatch(r"\d+ 个图片元素超过本次视觉增强数量限制.*|图片 asset_\w+ 的格式无法转换为视觉模型输入。", warning)
    )]
    if summary["abnormal"]:
        warnings.append(f"图片入库异常 {summary['abnormal']}/{summary['total']}，可查看图片明细。")
    snapshot["warnings"] = warnings


def restore_image_provenance(element: dict, content_type: str | None) -> None:
    """Derive missing diagnostics for snapshots created before the image table."""
    provenance = element["provenance"]
    payload = element["payload"]
    status = provenance.get("description_status")
    effective = has_effective_content(payload.get("ocr_text")) or has_effective_content(payload.get("vlm_caption"))
    if status not in ("completed", *ABNORMAL_STATUSES):
        status = "completed" if effective else "not_configured"
    source_fact = provenance.get("source_fact", "normal")
    if source_fact not in SOURCE_FACTS:
        source_fact = "normal"
    display_supported = provenance.get("display_supported", content_type in DISPLAY_IMAGE_TYPES)
    error = provenance.get("description_error")
    if not display_supported or status == "unsupported_image":
        status = "unsupported_image"
        display_supported = False
        if not error or error.get("code") not in {"IMAGE_DECODE_FAILED", "UNSUPPORTED_DISPLAY_FORMAT", "IMAGE_ASSET_NOT_FOUND"}:
            error = description_error("UNSUPPORTED_DISPLAY_FORMAT", retryable=False)
    elif status == "completed" and source_fact == "normal" and not effective:
        status = "low_quality"
    if status in ABNORMAL_STATUSES and not error:
        code = {"failed": "VISION_UPSTREAM_ERROR", "low_quality": "VISION_EMPTY_OUTPUT",
                "limit_reached": "VISION_LIMIT_REACHED", "not_configured": "VISION_NOT_CONFIGURED"}[status]
        error = description_error(code, retryable=True)
    provenance.update(description_status=status, description_error=None if status == "completed" else error,
                      source_fact=source_fact, display_supported=display_supported)
