"""基于标准 OpenAI 兼容接口的高可靠大模型翻译客户端。

融合优化特性：
1. 吸收参考代码01：SQLite 本地翻译缓存 + QPS 漏桶限流 + tenacity 指数退避重试 + 多模型 thinking/reasoning 参数适配；
2. 实体占位符保护：对金额、日期、编号等不可变实体自动替换为 ⟦E0⟧，翻译后无损还原，既防篡改又不漏翻；
3. 失败二分拆批：单批失败/超时/漏ID 时自动二分拆批重试直至单条兜底，根治“整批 30 条退回原文”；
4. 全语种漏译自检：检测英/泰/西/俄/中等多语种原样返回的可译文本，自动触发二次定向重译。
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

import requests

from src.config.languages import LANGUAGES, base_tag
from src.config.settings import settings
from src.schemas.translation import (
    TranslationBatchRequest,
    TranslationBatchResponse,
    TranslationItem,
)
from src.services.base import BaseTranslatorService
from src.services.entity_protector import (
    is_non_translatable,
    mask_entities,
    unmask_entities,
)
from src.services.translation_cache import RateLimiter, TranslationCache
from src.utils.logger import logger

try:
    from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential
    _HAS_TENACITY = True
except ImportError:
    _HAS_TENACITY = False


_SCRIPT_RANGES = {
    "zh": re.compile(r"[\u4e00-\u9fff]"),
    "th": re.compile(r"[\u0e00-\u0e7f]"),
    "ru": re.compile(r"[\u0400-\u04ff]"),
    "ja": re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]"),
    "ko": re.compile(r"[\uac00-\ud7af]"),
    "ar": re.compile(r"[\u0600-\u06ff]"),
}


class _RetryableHTTPError(RuntimeError):
    """可重试的瞬时 HTTP/网络异常（429 / 5xx / 连接错误）。"""


def _looks_untranslated(source: str, target: str, src_lang: str, dst_lang: str) -> bool:
    """判断译文是否疑似漏译（全语种通用检测）。"""
    if not source or not target:
        return False
    if source.strip() != target.strip():
        return False
    if is_non_translatable(source):
        return False

    src = base_tag(src_lang or "auto")
    dst = base_tag(dst_lang or "zh")
    if src == dst and src != "auto":
        return False

    # 1. 目标语为中文/泰文/俄文/日韩等非拉丁语系，而原文含明显异语种字符或拉丁词
    dst_rx = _SCRIPT_RANGES.get(dst)
    if dst_rx is not None:
        # 如果原文压根不含目标语字符，且包含至少 3 个字母/异语种字符，大概率漏译
        if not dst_rx.search(source):
            alpha_count = sum(1 for c in source if unicodedata.category(c).startswith("L"))
            # 排除纯全大写短缩写（如 "VAT", "PDF", "ISO"）
            if alpha_count >= 3 and not (source.isupper() and len(source.strip()) <= 5):
                return True
        # 如果原文包含明确非目标语脚本（如泰文翻中文，仍残留泰文）
        for tag, rx in _SCRIPT_RANGES.items():
            if tag != dst and len(rx.findall(source)) >= 2:
                return True
    else:
        # 2. 目标语为拉丁语系（en/es/fr/de 等）
        for tag, rx in _SCRIPT_RANGES.items():
            if len(rx.findall(source)) >= 2:
                return True
        words = re.findall(r"[A-Za-zÀ-ž]{3,}", source)
        if len(words) >= 2 and src != dst:
            return True

    return False


class LLMTranslatorClient(BaseTranslatorService):
    """高可靠大语言模型翻译适配器。"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        timeout: Optional[int] = None,
        max_tokens: Optional[int] = None,
        max_qps: Optional[float] = None,
        cache_enabled: Optional[bool] = None,
        cache_db: Optional[str] = None,
        thinking_mode: Optional[str] = None,
    ):
        self.base_url = (base_url or settings.LLM_BASE_URL).rstrip("/")
        self.api_key = api_key or settings.LLM_API_KEY
        self.model = model or settings.LLM_MODEL
        self.temperature = temperature if temperature is not None else settings.LLM_TEMPERATURE
        self.timeout = timeout or settings.LLM_TIMEOUT
        self.max_tokens = max_tokens or settings.LLM_MAX_TOKENS
        self.thinking_mode = (thinking_mode or settings.LLM_THINKING_MODE).lower()
        self.rate_limiter = RateLimiter(max_qps or settings.LLM_MAX_QPS)
        self.cache = TranslationCache(
            db_path=cache_db or settings.LLM_CACHE_DB,
            enabled=settings.LLM_CACHE_ENABLED if cache_enabled is None else cache_enabled,
        )
        self.last_stats: Dict[str, object] = {}

    def translate_batch(
        self, request: TranslationBatchRequest, *, workers: int = 3, deduplicate: bool = True
    ) -> TranslationBatchResponse:
        start_time = time.perf_counter()
        owners: Dict[object, TranslationItem] = {}
        mapping: Dict[str, str] = {}
        for item in request.items:
            key = (
                (item.source_text, item.block_type, item.context, item.cell_ocr)
                if deduplicate
                else item.id
            )
            first = owners.setdefault(key, item)
            mapping[item.id] = first.id

        # 1. 优先命中本地缓存 & 跳过纯不可译文本
        translated: Dict[str, TranslationItem] = {}
        pending: List[TranslationItem] = []
        cache_hits = 0

        for item in owners.values():
            if is_non_translatable(item.source_text):
                translated[item.id] = item.model_copy(
                    update={"target_text": item.source_text, "outcome": "protected"}
                )
                continue

            cached = self.cache.get(
                self.model,
                request.source_lang,
                request.target_lang,
                request.doc_type,
                item.source_text,
                context=item.block_type or "",
            )
            if cached is not None:
                cache_hits += 1
                translated[item.id] = item.model_copy(
                    update={
                        "target_text": cached,
                        "outcome": "model_identity" if cached == item.source_text else "translated",
                    }
                )
                continue

            pending.append(item)

        # 2. 动态小批次切分（默认 12 条 / 3200 字符）
        batch_limit = max(1, min(20, settings.LLM_BATCH_SIZE))
        chunks: List[List[TranslationItem]] = []
        current: List[TranslationItem] = []
        length = 0
        for item in pending:
            size = len(item.source_text) + len(item.cell_ocr or "")
            if current and (len(current) >= batch_limit or length + size > 3200):
                chunks.append(current)
                current, length = [], 0
            current.append(item)
            length += size
        if current:
            chunks.append(current)

        def _process_chunk(chunk: List[TranslationItem]) -> List[TranslationItem]:
            results = self._translate_chunk_resilient(
                chunk, request.target_lang, request.doc_type, request.source_lang
            )
            # 3. 全语种漏译自检与定向二次重译
            by_id = {t.id: t for t in results}
            retry_items = [
                item
                for item in chunk
                if _looks_untranslated(
                    item.source_text,
                    by_id[item.id].target_text,
                    request.source_lang,
                    request.target_lang,
                )
            ]
            if retry_items:
                logger.info("检测到 %d 条疑似漏译，触发定向复核重译", len(retry_items))
                revised = self._translate_chunk_resilient(
                    retry_items,
                    request.target_lang,
                    request.doc_type,
                    request.source_lang,
                    review_identity=True,
                )
                for r in revised:
                    by_id[r.id] = r
                results = [by_id[item.id] for item in chunk]
            return results

        if chunks:
            with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
                for batch in pool.map(_process_chunk, chunks):
                    for res in batch:
                        translated[res.id] = res
                        if res.outcome in ("translated", "model_identity") and res.target_text:
                            self.cache.set(
                                self.model,
                                request.source_lang,
                                request.target_lang,
                                request.doc_type,
                                res.source_text,
                                res.target_text,
                                context=res.block_type or "",
                            )

        all_translated_items = []
        for item in request.items:
            result = translated[mapping[item.id]]
            all_translated_items.append(
                item.model_copy(
                    update={"target_text": result.target_text, "outcome": result.outcome}
                )
            )

        cost_ms = (time.perf_counter() - start_time) * 1000
        self.last_stats = dict(
            fields=len(request.items),
            unique=len(owners),
            cache_hits=cache_hits,
            batches=len(chunks),
            workers=workers,
            elapsed_s=round(cost_ms / 1000, 2),
        )
        return TranslationBatchResponse(
            items=all_translated_items,
            model=self.model,
            cost_time_ms=cost_ms,
        )

    def _translate_chunk_resilient(
        self,
        chunk: List[TranslationItem],
        target_lang: str,
        doc_type: str,
        source_lang: str = "auto",
        review_identity: bool = False,
    ) -> List[TranslationItem]:
        """带二分拆批兜底的批次翻译：单批失败或大面积漏 ID 时自动二分拆分重试。"""
        results = self._translate_chunk(
            chunk, target_lang, doc_type, source_lang, review_identity=review_identity
        )
        failed = [
            item
            for item, res in zip(chunk, results)
            if res.outcome in ("service_error", "timeout", "missing_id", "placeholder_broken")
        ]
        if not failed:
            return results

        # 若仅有少量缺失且不是整批失败，直接针对失败条目重译一次
        if len(failed) < len(chunk):
            retried = self._translate_chunk_resilient(
                failed, target_lang, doc_type, source_lang, review_identity=review_identity
            )
            replacements = {r.id: r for r in retried}
            return [replacements.get(r.id, r) for r in results]

        # 整批均失败：若批次 > 1，二分拆批递归重试
        if len(chunk) > 1:
            mid = len(chunk) // 2
            logger.warning("批次（%d 条）翻译失败，自动二分拆分为 %d + %d 重试", len(chunk), mid, len(chunk) - mid)
            left = self._translate_chunk_resilient(
                chunk[:mid], target_lang, doc_type, source_lang, review_identity=review_identity
            )
            right = self._translate_chunk_resilient(
                chunk[mid:], target_lang, doc_type, source_lang, review_identity=review_identity
            )
            return left + right

        return results

    def _post_chat_completion(self, body: Dict[str, object]) -> Dict[str, object]:
        """带 QPS 限流与指数退避重试的 HTTP 请求。"""
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        def _do_request() -> Dict[str, object]:
            self.rate_limiter.wait()
            resp = requests.post(url, json=body, headers=headers, timeout=self.timeout)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise _RetryableHTTPError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json()

        if _HAS_TENACITY:
            wrapped = retry(
                retry=retry_if_exception_type((_RetryableHTTPError, requests.exceptions.ConnectionError)),
                stop=stop_after_attempt(3),
                wait=wait_exponential(multiplier=1, min=1, max=8),
                reraise=True,
            )(_do_request)
            return wrapped()
        return _do_request()

    def _build_request_body(self, system_prompt: str, user_prompt: str) -> Dict[str, object]:
        body: Dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        mode = self.thinking_mode
        model_lower = self.model.lower()
        if mode == "disabled" or (mode == "auto" and "deepseek" in model_lower):
            body["thinking"] = {"type": "disabled"}
        elif mode == "chat_template_off" or (mode == "auto" and ("qwen" in model_lower or "vllm" in model_lower)):
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return body

    def _translate_chunk(
        self,
        chunk: List[TranslationItem],
        target_lang: str,
        doc_type: str,
        source_lang: str = "auto",
        review_identity: bool = False,
    ) -> List[TranslationItem]:
        """单批次核心调用：带实体占位符保护与 JSON 容错解析。"""
        keys = {item.id: str(i) for i, item in enumerate(chunk, 1)}
        entity_maps: Dict[str, Dict[str, str]] = {}
        input_payload = []

        for item in chunk:
            masked_text, ent_map = mask_entities(item.source_text)
            entity_maps[item.id] = ent_map
            entry: Dict[str, object] = {
                "id": keys[item.id],
                "text": masked_text,
                "type": item.block_type,
            }
            if item.cell_ocr:
                entry["同格扫描文字供校对"] = item.cell_ocr
            input_payload.append(entry)

        system_prompt = self._build_system_prompt(target_lang, doc_type, review_identity=review_identity)
        user_prompt = (
            f"源语言代码: {source_lang}，目标语言代码: {target_lang}\n"
            f"待翻译文本列表 (JSON格式):\n"
            f"{json.dumps(input_payload, ensure_ascii=False, indent=2)}\n\n"
            f"请严格按要求的 JSON 格式输出结果，不要输出任何额外解释。"
        )
        body = self._build_request_body(system_prompt, user_prompt)

        try:
            logger.info("→ LLM 请求: model=%s batch_size=%d timeout=%ds", self.model, len(chunk), self.timeout)
            data = self._post_chat_completion(body)
            msg = data["choices"][0]["message"]

            content = msg.get("content")
            if content is None or content == "":
                reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
                if reasoning:
                    logger.warning("content 为空，尝试从 reasoning 字段提取结果")
                    content = reasoning
                else:
                    logger.warning("LLM 返回 content 和 reasoning 均为空，降级保留原文")
                    return self._fallback_identity(chunk)

            result_map = self._parse_llm_json_response(content)
            if not result_map:
                logger.warning("JSON 解析结果为空（批次大小 %d），降级保留原文", len(chunk))
                return self._fallback_identity(chunk)

            output_items: List[TranslationItem] = []
            for item in chunk:
                raw_target = result_map.get(keys[item.id], "").strip()
                if not raw_target:
                    output_items.append(
                        TranslationItem(
                            id=item.id,
                            page_idx=item.page_idx,
                            source_text=item.source_text,
                            target_text=item.source_text,
                            outcome="missing_id",
                            bbox=item.bbox,
                            block_type=item.block_type,
                        )
                    )
                    continue

                restored, ok = unmask_entities(raw_target, entity_maps[item.id])
                if not ok:
                    logger.warning("ID %s 实体占位符未完全保留，标记重试: %s -> %s", item.id, item.source_text[:30], raw_target[:30])
                    output_items.append(
                        TranslationItem(
                            id=item.id,
                            page_idx=item.page_idx,
                            source_text=item.source_text,
                            target_text=item.source_text,
                            outcome="placeholder_broken",
                            bbox=item.bbox,
                            block_type=item.block_type,
                        )
                    )
                    continue

                outcome = "model_identity" if restored == item.source_text else "translated"
                output_items.append(
                    TranslationItem(
                        id=item.id,
                        page_idx=item.page_idx,
                        source_text=item.source_text,
                        target_text=restored,
                        outcome=outcome,
                        bbox=item.bbox,
                        block_type=item.block_type,
                    )
                )
            logger.debug(f"output_items: {output_items}")
            return output_items

        except requests.exceptions.Timeout:
            logger.error("LLM 请求超时 (%ds)", self.timeout)
            return self._fallback_identity(chunk, "timeout")
        except Exception as e:
            logger.error("LLM 翻译过程异常: %s", e)
            return self._fallback_identity(chunk)

    def _build_system_prompt(self, target_lang: str, doc_type: str, review_identity: bool = False) -> str:
        lang_name = {
            "zh": "中文（简体）", "zh-tw": "中文（繁體）",
            "en": "English", "ja": "日本語", "ko": "한국어",
            "fr": "Français", "de": "Deutsch", "es": "Español",
            "ru": "Русский", "ar": "العربية", "pt": "Português",
            "th": "ภาษาไทย",
        }.get(target_lang, LANGUAGES.get(base_tag(target_lang), (target_lang,))[0])

        extra = (
            "\n【复核指令】以下条目上一轮被原样返回，请务必将其中所有非专名的源语言词汇翻译为目标语言，"
            "仅保留真正的品牌名、占位符和缩写。"
            if review_identity
            else ""
        )

        doc_hint = (
            "请根据文本上下文自动判断文档领域（财务票据、法律合同、技术或通用文档）并选用对应规范术语。"
            if not doc_type or doc_type.lower() in ("auto", "general")
            else f"参考文档领域: {doc_type}。"
        )
        return (
            f"你是一个顶级的多语言文档、法律合同与财务票据翻译专家。\n"
            f"{doc_hint}目标语言: {lang_name}（代码: {target_lang}）。\n\n"
            f"翻译规则（严格遵守）:\n"
            f"1. 翻译 JSON 数组中每个对象的 'text' 字段，ID 保持不变，严禁遗漏任何条目；\n"
            f"2. 文本中的 ⟦E0⟧、⟦E1⟧ 等占位符代表金额、日期或编号，【绝对禁止】修改、删除或拆分占位符，必须原样保留在译文合理位置；\n"
            f"3. 财务/法律术语使用对应语言的规范术语（如 subtotal→小计，VAT→增值税，Invoice→发票）；\n"
            f"4. 译文尽量简洁自然，不超过原文字数的 1.5 倍，适合原位排版；\n"
            f"5. 自动识别每条文本的源语言（含中文、英文、泰文、西班牙文、俄文等），全部翻译为目标语言；\n"
            f"6. 同一格的双语标签只输出一次目标语标注；扫描文字仅用于校对错字，不补全缺失商品名；\n"
            f"7. 输出仅包含以下 JSON，不添加任何解释、Markdown 代码块或前后缀文字：\n"
            f'{{"translations": [{{"id": "<原id>", "translated": "<译文>"}}]}}'
            f"{extra}"
        )

    def _parse_llm_json_response(self, text: str) -> Dict[str, str]:
        """容错解析大模型输出的 JSON 文本。"""
        cleaned = text.strip()
        for prefix in ("```json", "```JSON", "```"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix):]
                break
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip().lstrip("\ufeff")

        try:
            data = json.loads(cleaned)
            return self._extract_mapping_from_parsed(data)
        except json.JSONDecodeError:
            pass

        brace_match = re.search(r"\{[\s\S]*\}", cleaned)
        if brace_match:
            try:
                data = json.loads(brace_match.group())
                return self._extract_mapping_from_parsed(data)
            except json.JSONDecodeError:
                pass

        logger.warning("JSON 完整解析失败，启用正则提取。原始文本片段: %s", cleaned[:300])
        pattern = re.compile(
            r'"id"\s*:\s*"([^"]+)"\s*,\s*"(?:translated|text|target_text)"\s*:\s*"((?:[^"\\]|\\.)*)"'
        )
        matches = pattern.findall(cleaned)
        return {m[0]: m[1].replace('\\"', '"') for m in matches}

    def _extract_mapping_from_parsed(self, data) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        items = data.get("translations") if isinstance(data, dict) else None
        if items is None and isinstance(data, list):
            items = data
        if isinstance(items, list):
            for obj in items:
                if isinstance(obj, dict) and "id" in obj:
                    val = (
                        obj.get("translated")
                        or obj.get("text")
                        or obj.get("target_text")
                        or ""
                    )
                    mapping[str(obj["id"])] = str(val)
        return mapping

    def _fallback_identity(self, chunk: List[TranslationItem], reason: str = "service_error") -> List[TranslationItem]:
        return [
            TranslationItem(
                id=item.id,
                page_idx=item.page_idx,
                source_text=item.source_text,
                target_text=item.source_text,
                outcome=reason,
                bbox=item.bbox,
                block_type=item.block_type,
            )
            for item in chunk
        ]
