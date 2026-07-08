from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import jieba

from common.io_utils import append_jsonl, read_json, read_text, read_yaml, write_json, write_text
from common.logging_utils import now_iso
from common.path_utils import resolve_cli_path, resolve_from_file


STOPWORDS = {
    "如何",
    "怎么",
    "什么",
    "这个",
    "一个",
    "系统",
    "请",
    "帮",
    "我",
    "你",
    "他",
    "她",
    "它",
    "我们",
    "并",
    "和",
    "与",
    "的",
    "了",
    "是",
    "在",
    "中",
    "对",
    "把",
    "将",
    "吗",
    "呢",
}

GENERIC_KEYWORD_DF_RATIO = 0.6
GENERIC_FALLBACK_TOP_K = 3
GENERIC_FALLBACK_MIN_SCORE = 5


def extract_keywords(query: str | None) -> list[str]:
    if not query:
        return []
    keywords = []
    seen = set()
    for raw_word in jieba.lcut(query):
        word = raw_word.strip()
        if not word or word in STOPWORDS:
            continue
        if re.fullmatch(r"[\s，。！？、,.!?;；:：()（）\[\]{}<>《》'\"“”`~@#$%^&*_+=|\\/-]+", word):
            continue
        if len(word) <= 1 and not re.fullmatch(r"[A-Za-z0-9]+", word):
            continue
        key = word.lower() if re.fullmatch(r"[A-Za-z0-9_.-]+", word) else word
        if key not in seen:
            seen.add(key)
            keywords.append(word)
    return keywords


def _count_hits(text: str, keywords: list[str]) -> int:
    haystack = text.lower()
    return sum(haystack.count(keyword.lower()) for keyword in keywords)


def _matched_keywords(texts: list[str], keywords: list[str]) -> list[str]:
    haystack = "\n".join(texts).lower()
    return [keyword for keyword in keywords if keyword.lower() in haystack]


def _default_min_keyword_hits(keywords: list[str]) -> int:
    '''根据关键词数量，给出默认的最小命中关键词数'''
    if len(keywords) <= 1:
        return 1
    if len(keywords) <= 3:
        return 2
    return 3


def _keyword_document_frequency(candidates: list[dict], keywords: list[str]) -> dict[str, int]:
    document_frequency = {keyword: 0 for keyword in keywords}
    for candidate in candidates:
        matched = set(_matched_keywords([candidate["title"], candidate["summary"], candidate["content"]], keywords))
        for keyword in matched:
            document_frequency[keyword] += 1
    return document_frequency


def _dynamic_keyword_groups(candidates: list[dict], keywords: list[str], ratio_threshold: float = GENERIC_KEYWORD_DF_RATIO) -> tuple[list[str], list[str], dict[str, int]]:
    '''根据关键词在候选 memory 中出现的频率，把关键词分成“泛关键词”和“具体关键词”'''
    if not keywords or not candidates:
        return [], keywords, {keyword: 0 for keyword in keywords}
    # 统计每个关键词在文档中出现的数量
    document_frequency = _keyword_document_frequency(candidates, keywords)
    total = len(candidates)
    generic_keywords = []
    specific_keywords = []
    for keyword in keywords:
        # 计算每个关键词的出现比例
        ratio = document_frequency.get(keyword, 0) / total
        if total > 1 and ratio >= ratio_threshold:
            generic_keywords.append(keyword)
        else:
            specific_keywords.append(keyword)
    return generic_keywords, specific_keywords, document_frequency


def _resolve_memory_document(root: Path, relative_path: str) -> Path:
    document_path = (root / relative_path).resolve()
    document_path.relative_to(root.resolve())
    return document_path


def _vector_retrieval_config(config_path: str | Path) -> dict:
    path = Path(config_path).resolve()
    config = read_yaml(path)
    memory = config.get("memory", {}) if isinstance(config, dict) else {}
    raw = memory.get("vector_retrieval", {}) if isinstance(memory, dict) else {}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("memory.vector_retrieval must be an object")
    backend = raw.get("backend", "sentence_transformers")
    if backend not in {"sentence_transformers", "fastembed"}:
        raise ValueError(f"unsupported vector backend: {backend}")
    model_name_or_path = raw.get(
        "model_name_or_path",
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    )
    if not isinstance(model_name_or_path, str) or not model_name_or_path.strip():
        raise ValueError("vector_retrieval.model_name_or_path must be a non-empty string")
    device = raw.get("device", "cpu")
    if not isinstance(device, str) or not device.strip():
        raise ValueError("vector_retrieval.device must be a non-empty string")
    normalize_embeddings = raw.get("normalize_embeddings", True)
    if not isinstance(normalize_embeddings, bool):
        raise ValueError("vector_retrieval.normalize_embeddings must be true or false")
    batch_size = raw.get("batch_size", 16)
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
        raise ValueError("vector_retrieval.batch_size must be a positive integer")
    threads = raw.get("threads", 2)
    if threads is not None and (not isinstance(threads, int) or isinstance(threads, bool) or threads <= 0):
        raise ValueError("vector_retrieval.threads must be a positive integer")
    local_files_only = raw.get("local_files_only", False)
    if not isinstance(local_files_only, bool):
        raise ValueError("vector_retrieval.local_files_only must be true or false")
    hf_endpoint = raw.get("hf_endpoint")
    if hf_endpoint is not None and not isinstance(hf_endpoint, str):
        raise ValueError("vector_retrieval.hf_endpoint must be a string")
    cache_dir = raw.get("cache_dir")
    cache_folder = None
    if cache_dir:
        if not isinstance(cache_dir, str):
            raise ValueError("vector_retrieval.cache_dir must be a string")
        cache_folder = str(resolve_from_file(cache_dir, path))
    return {
        "backend": backend,
        "model_name_or_path": model_name_or_path,
        "device": device,
        "normalize_embeddings": normalize_embeddings,
        "batch_size": batch_size,
        "threads": threads,
        "local_files_only": local_files_only,
        "hf_endpoint": hf_endpoint,
        "cache_folder": cache_folder,
    }


def _memory_search_documents(config_path: str | Path, use_global_memory: bool) -> tuple[list[dict], list[dict]]:
    paths = _memory_paths(config_path)
    index = _read_index(paths["index"])
    documents = []
    errors = []
    for memory_id, metadata in index.items():
        if not isinstance(metadata, dict):
            errors.append({"memory_id": memory_id, "type": "InvalidMetadata", "message": "memory metadata is not an object"})
            continue
        if metadata.get("memory_type") == "global" and not use_global_memory:
            continue
        relative_path = metadata.get("path")
        if not isinstance(relative_path, str):
            errors.append({"memory_id": memory_id, "type": "InvalidMetadata", "message": "memory path is missing"})
            continue
        try:
            document_path = _resolve_memory_document(paths["root"], relative_path)
        except ValueError:
            errors.append({"memory_id": memory_id, "type": "InvalidPath", "message": "memory path escapes root"})
            continue
        if not document_path.is_file():
            errors.append({"memory_id": memory_id, "type": "FileNotFoundError", "message": f"memory file not found: {relative_path}"})
            continue
        content = read_text(document_path)
        title = str(metadata.get("title", memory_id))
        summary = str(metadata.get("summary", ""))
        documents.append(
            {
                "memory_id": memory_id,
                "memory_type": metadata.get("memory_type"),
                "title": title,
                "summary": summary,
                "path": relative_path,
                "content": content,
                "embedding_text": f"{title}\n{summary}\n{content}",
            }
        )
    return documents, errors


def search_memory_vector_topk(
    config_path: str, # memory.yaml
    query: str,
    top_k: int,
    use_global_memory: bool,
) -> dict:
    # 校验query topk
    if not query:
        raise ValueError("vector retrieval requires --query")
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
        raise ValueError("top_k must be a positive integer")
    # 向量编码配置 & 列出全部memory
    vector_config = _vector_retrieval_config(config_path)
    documents, errors = _memory_search_documents(config_path, use_global_memory)
    # 未检索到memory文件，返回空与配置信息
    if not documents:
        return {
            "retrieval_mode": "vector",
            "vector_backend": vector_config["backend"],
            "embedding_model": vector_config["model_name_or_path"],
            "embedding_device": vector_config["device"],
            "normalize_embeddings": vector_config["normalize_embeddings"],
            "local_files_only": vector_config["local_files_only"],
            "top_k": top_k,
            "candidate_count": 0,
            "retrieval_results": [],
            "retrieval_errors": errors,
        }
    # 配置huggingface 镜像
    if vector_config["hf_endpoint"]:
        os.environ.setdefault("HF_ENDPOINT", vector_config["hf_endpoint"])
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("vector retrieval requires numpy in the active environment") from exc
    # 取出memory文档
    embedding_texts = [item["embedding_text"] for item in documents]
    if vector_config["backend"] == "sentence_transformers":
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError("sentence_transformers backend requires sentence-transformers") from exc
        model_kwargs = {"device": vector_config["device"], "local_files_only": vector_config["local_files_only"]}
        if vector_config["cache_folder"]:
            model_kwargs["cache_folder"] = vector_config["cache_folder"]
        model = SentenceTransformer(vector_config["model_name_or_path"], **model_kwargs)
        query_embedding = model.encode(
            [query],
            batch_size=1,
            convert_to_numpy=True,
            normalize_embeddings=vector_config["normalize_embeddings"],
            show_progress_bar=False,
        )
        document_embeddings = model.encode(
            embedding_texts,
            batch_size=vector_config["batch_size"],
            convert_to_numpy=True,
            normalize_embeddings=vector_config["normalize_embeddings"],
            show_progress_bar=False,
        )
    else:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise RuntimeError("fastembed backend requires fastembed and onnxruntime") from exc
        if not vector_config["cache_folder"]:
            raise ValueError("fastembed backend requires vector_retrieval.cache_dir")
        model = TextEmbedding(
            model_name=vector_config["model_name_or_path"],
            cache_dir=vector_config["cache_folder"],
            threads=vector_config["threads"],
            cuda=False,
            local_files_only=vector_config["local_files_only"],
        )
        query_embedding = list(model.embed([query], batch_size=1))
        document_embeddings = list(model.embed(embedding_texts, batch_size=vector_config["batch_size"]))
    query_vector = np.asarray(query_embedding[0], dtype=np.float32)
    document_vectors = np.asarray(document_embeddings, dtype=np.float32)
    if vector_config["normalize_embeddings"]:
        similarities = document_vectors @ query_vector
    else:
        query_norm = max(float(np.linalg.norm(query_vector)), 1e-12)
        document_norms = np.maximum(np.linalg.norm(document_vectors, axis=1), 1e-12)
        similarities = (document_vectors @ query_vector) / (document_norms * query_norm)

    results = []
    for document, similarity in zip(documents, similarities):
        score = round(float(similarity), 6)
        results.append(
            {
                "memory_id": document["memory_id"],
                "memory_type": document["memory_type"],
                "title": document["title"],
                "path": document["path"],
                "score": score,
                "similarity": score,
            }
        )
    results.sort(key=lambda item: (-item["score"], item["memory_id"]))
    return {
        "retrieval_mode": "vector",
        "vector_backend": vector_config["backend"],
        "embedding_model": vector_config["model_name_or_path"],
        "embedding_device": vector_config["device"],
        "normalize_embeddings": vector_config["normalize_embeddings"],
        "local_files_only": vector_config["local_files_only"],
        "top_k": top_k,
        "candidate_count": len(documents),
        "retrieval_results": results[:top_k],
        "retrieval_errors": errors,
    }


def search_memory_topk(
    config_path: str,
    query: str,
    top_k: int,
    use_global_memory: bool,
    min_score: int = 1, # 最低分数
    min_keyword_hits: int | None = None, # 最少命中几个关键词
) -> dict:
    if not query:
        raise ValueError("keyword retrieval requires --query")
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
        raise ValueError("top_k must be a positive integer")
    if not isinstance(min_score, int) or isinstance(min_score, bool) or min_score < 0:
        raise ValueError("min_score must be a non-negative integer")
    # 读取 memory 路径配置、索引文件，并从 query 里提取关键词
    paths = _memory_paths(config_path)
    index = _read_index(paths["index"])
    keywords = extract_keywords(query)
    candidates = []
    errors = []
    for memory_id, metadata in index.items():
        if not isinstance(metadata, dict):
            errors.append({"memory_id": memory_id, "type": "InvalidMetadata", "message": "memory metadata is not an object"})
            continue
        if metadata.get("memory_type") == "global" and not use_global_memory:
            continue
        relative_path = metadata.get("path")
        if not isinstance(relative_path, str):
            errors.append({"memory_id": memory_id, "type": "InvalidMetadata", "message": "memory path is missing"})
            continue
        try:
            document_path = _resolve_memory_document(paths["root"], relative_path) # md文件从相对路径转为绝对路径
        except ValueError:
            errors.append({"memory_id": memory_id, "type": "InvalidPath", "message": "memory path escapes root"})
            continue
        if not document_path.is_file():
            errors.append({"memory_id": memory_id, "type": "FileNotFoundError", "message": f"memory file not found: {relative_path}"})
            continue
        content = read_text(document_path)
        title = str(metadata.get("title", memory_id))
        summary = str(metadata.get("summary", ""))
        title_hits = _count_hits(title, keywords)
        summary_hits = _count_hits(summary, keywords)
        content_hits = _count_hits(content, keywords)
        candidates.append(
            {
                "memory_id": memory_id,
                "memory_type": metadata.get("memory_type"),
                "title": title,
                "summary": summary,
                "path": relative_path,
                "content": content,
                "score": title_hits * 3 + summary_hits * 2 + content_hits,
                "title_hits": title_hits,
                "summary_hits": summary_hits,
                "content_hits": content_hits,
                "matched_keywords": _matched_keywords([title, summary, content], keywords), # 记录命中哪些关键词
            }
        )
    # 泛词 特异词 每个关键词出现的文档数
    generic_keywords, specific_keywords, keyword_document_frequency = _dynamic_keyword_groups(candidates, keywords)
    # 只保留命中了的特异词
    active_specific_keywords = [keyword for keyword in specific_keywords if keyword_document_frequency.get(keyword, 0) > 0]
    # 没有任何特异词命中文档
    generic_fallback = bool(keywords and not active_specific_keywords)
    filter_keywords = keywords if generic_fallback else active_specific_keywords

    # 自动设置最小命中数：
    if min_keyword_hits is None:
        min_keyword_hits = _default_min_keyword_hits(filter_keywords)
    # 
    if not isinstance(min_keyword_hits, int) or isinstance(min_keyword_hits, bool) or min_keyword_hits < 0:
        raise ValueError("min_keyword_hits must be a non-negative integer")
    # 当不区分泛词和特异词时少返回、严筛选
    effective_top_k = min(top_k, GENERIC_FALLBACK_TOP_K) if generic_fallback else top_k
    effective_min_score = max(min_score, GENERIC_FALLBACK_MIN_SCORE) if generic_fallback else min_score

    results = []
    for candidate in candidates:
        # 当前文档命中的过滤后的关键词
        matched_filter_keywords = _matched_keywords(
            [candidate["title"], candidate["summary"], candidate["content"]],
            filter_keywords,
        )
        if candidate["score"] < effective_min_score or len(matched_filter_keywords) < min_keyword_hits:
            continue
        results.append(
            {
                "memory_id": candidate["memory_id"],
                "memory_type": candidate["memory_type"],
                "title": candidate["title"],
                "path": candidate["path"],
                "score": candidate["score"],
                "title_hits": candidate["title_hits"],
                "summary_hits": candidate["summary_hits"],
                "content_hits": candidate["content_hits"],
                "matched_keywords": candidate["matched_keywords"],
                "matched_keyword_count": len(candidate["matched_keywords"]),
                "matched_filter_keywords": matched_filter_keywords,
                "matched_filter_keyword_count": len(matched_filter_keywords),
            }
        )
    #   排序：分数高的排前面；分数一样时按 memory_id 排序，保证稳定。
    results.sort(key=lambda item: (-item["score"], item["memory_id"]))
    return {
        "retrieval_mode": "keyword",
        "top_k": top_k,
        "effective_top_k": effective_top_k,
        "min_score": min_score,
        "effective_min_score": effective_min_score,
        "min_keyword_hits": min_keyword_hits,
        "keywords": keywords,
        "generic_keywords": generic_keywords,
        "specific_keywords": specific_keywords,
        "active_specific_keywords": active_specific_keywords,
        "keyword_document_frequency": keyword_document_frequency,
        "generic_fallback": generic_fallback,
        "scanned_document_count": len(candidates),
        "candidate_count": len(results),
        "retrieval_results": results[:effective_top_k],
        "retrieval_errors": errors,
    }


def _memory_paths(config_path: str | Path) -> dict[str, Path | int]:
    path = Path(config_path).resolve()
    config = read_yaml(path)
    # memory.yaml是字典 其中的 memory.yaml 也是字典
    if not isinstance(config, dict) or not isinstance(config.get("memory"), dict):
        raise ValueError("memory.yaml must define a memory object")
    memory = config["memory"]
    required = ["root_dir", "global_memory_dir", "conversation_memory_dir", "index_path", "max_memory_chars"]
    missing = [name for name in required if name not in memory]
    if missing:
        raise ValueError(f"memory.yaml missing: {', '.join(missing)}")
    root = resolve_from_file(memory["root_dir"], path) # 将配置文件所在位置用绝对位置进行解析
    max_chars = memory["max_memory_chars"]
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars <= 0:
        raise ValueError("max_memory_chars must be a positive integer")
    return {
        "root": root,
        "global": root / memory["global_memory_dir"],
        "conversations": root / memory["conversation_memory_dir"],
        "index": root / memory["index_path"],
        "max_chars": max_chars,
    }


def _read_index(index_path: Path) -> dict:
    if not index_path.exists():
        return {}
    index = read_json(index_path)
    if not isinstance(index, dict):
        raise ValueError("memory_index.json must be an object")
    return index


def load_memory(
    config_path: str,
    selected_memory_ids: list[str],
    use_global_memory: bool,
    query: str | None = None,
    outdir: str | None = None,
    retrieval: dict | None = None,
) -> dict:
    if not isinstance(selected_memory_ids, list) or not all(isinstance(item, str) for item in selected_memory_ids):
        raise ValueError("selected_memory_ids must be a list of strings")
    paths = _memory_paths(config_path)
    index = _read_index(paths["index"])
    # 准备最终要加载的 memory id 列表
    ordered_ids = []
    if use_global_memory:
        ordered_ids.extend(sorted(key for key, item in index.items() if item.get("memory_type") == "global"))
    ordered_ids.extend(selected_memory_ids)
    # 去重并保持顺序
    ordered_ids = list(dict.fromkeys(ordered_ids))

    docs = [] # 成功加载的 memory 文档
    errors = [] # 加载失败的错误
    remaining = int(paths["max_chars"]) # 还能加载多少字符
    any_truncated = False

    for memory_id in ordered_ids:
        metadata = index.get(memory_id)
        if not isinstance(metadata, dict):
            errors.append({"memory_id": memory_id, "type": "MemoryNotFound", "message": "memory_id does not exist"})
            continue
        relative_path = metadata.get("path")
        if not isinstance(relative_path, str):
            errors.append({"memory_id": memory_id, "type": "InvalidMetadata", "message": "memory path is missing"})
            continue
        document_path = (paths["root"] / relative_path).resolve()
        try:
            document_path.relative_to(paths["root"].resolve())
        except ValueError:
            errors.append({"memory_id": memory_id, "type": "InvalidPath", "message": "memory path escapes root"})
            continue
        if not document_path.is_file():
            errors.append({"memory_id": memory_id, "type": "FileNotFoundError", "message": f"memory file not found: {relative_path}"})
            continue
        original = read_text(document_path)
        included = original[:remaining] if remaining > 0 else ""
        truncated = len(included) < len(original)
        any_truncated = any_truncated or truncated
        if included:
            docs.append(
                {
                    "memory_id": memory_id,
                    "memory_type": metadata.get("memory_type"),
                    "title": metadata.get("title", memory_id),
                    "path": relative_path,
                    "content": included,
                    "original_chars": len(original),
                    "included_chars": len(included),
                    "truncated": truncated,
                }
            )
            remaining -= len(included)
    # 3 种加载状态
    if errors and docs:
        status = "partial"
    elif errors:
        status = "error"
    else:
        status = "success"
    result = {
        "status": status,
        "query": query,
        "selected_memory_docs": docs,
        "max_memory_chars": paths["max_chars"],
        "total_chars": sum(item["included_chars"] for item in docs),
        "truncated": any_truncated,
        "errors": errors,
    }
    # 传入了检索结果，比如 keyword/vector 检索返回值，就合并进最终结果
    if retrieval:
        result.update(retrieval)
    if outdir:
        output_dir = Path(outdir)
        write_json(result, output_dir / "selected_memory.json")
        append_jsonl(
            {
                "timestamp": now_iso(),
                "operation": "load",
                "status": status,
                "selected_ids": [item["memory_id"] for item in docs],
                "errors": errors,
            },
            output_dir / "memory_log.jsonl",
        )
    return result


def _compression_config(config_path: str | Path) -> dict:
    '''读取 memory.yaml 里的压缩配置'''
    path = Path(config_path).resolve()
    config = read_yaml(path)
    memory = config.get("memory", {}) if isinstance(config, dict) else {}
    raw = memory.get("compression", {}) if isinstance(memory, dict) else {}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("memory.compression must be an object")
    method = raw.get("method", "llm")
    if method not in {"none", "llm"}:
        raise ValueError("compression.method only supports none or llm; rule/auto compression is disabled")
    max_doc_chars = raw.get("max_doc_chars", 1600)
    max_answer_chars = raw.get("max_answer_chars", 600)
    max_message_chars = raw.get("max_message_chars", 260)
    max_messages = raw.get("max_messages", 8)
    max_trace_chars = raw.get("max_trace_chars", 600)
    for name, value in {
        "max_doc_chars": max_doc_chars,
        "max_answer_chars": max_answer_chars,
        "max_message_chars": max_message_chars,
        "max_messages": max_messages,
        "max_trace_chars": max_trace_chars,
    }.items():
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"compression.{name} must be a positive integer")
    llm_raw = raw.get("llm", {})
    if llm_raw is None:
        llm_raw = {}
    if not isinstance(llm_raw, dict):
        raise ValueError("memory.compression.llm must be an object")
    model_config = llm_raw.get("model_config")
    if model_config:
        if not isinstance(model_config, str):
            raise ValueError("compression.llm.model_config must be a string")
        model_config = str(resolve_from_file(model_config, path))
    return {
        "enabled": bool(raw.get("enabled", True)),
        "method": method,
        "max_doc_chars": max_doc_chars,
        "max_answer_chars": max_answer_chars,
        "max_message_chars": max_message_chars,
        "max_messages": max_messages,
        "max_trace_chars": max_trace_chars,
        "llm": {
            "enabled": bool(llm_raw.get("enabled", True)),
            "model_config": model_config,
            "max_input_chars": int(llm_raw.get("max_input_chars", 6000)),
            "max_new_tokens": int(llm_raw.get("max_new_tokens", 512)),
        },
    }


# Rule/truncation compression is disabled; local Qwen LLM compression is the only active compressor.
"""
def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    candidate = text[:max_chars].rstrip()
    sentence_end = max(candidate.rfind(mark) for mark in ["。", "！", "？", ".", "!", "?", "\n"])
    if sentence_end >= max_chars // 2:
        candidate = candidate[: sentence_end + 1].rstrip()
    return candidate + "\n[内容已压缩]", True


def _summarize_answer_rule(answer: str, max_chars: int) -> tuple[str, bool]:
    if len(answer) <= max_chars:
        return answer, False
    priority_words = ["总结", "结论", "最终", "因此", "所以", "建议", "需要", "可以", "实现", "结果", "注意", "已完成"]
    parts = [part.strip() for part in re.split(r"(?<=[。！？!?])\s*|\n+", answer) if part.strip()]
    selected = []
    for part in parts:
        if any(word in part for word in priority_words):
            selected.append(part)
    for part in parts:
        stripped = part.lstrip()
        if stripped.startswith(("-", "*")) or re.match(r"^(\d+[.、]|（\d+）)", stripped):
            if part not in selected:
                selected.append(part)
    for part in parts[:3]:
        if part not in selected:
            selected.append(part)
    summary = "\n".join(selected)
    return _truncate_text(summary, max_chars)


def _summarize_messages_rule(messages: list[dict], max_messages: int, max_message_chars: int) -> tuple[list[dict], bool]:
    selected = []
    if messages:
        selected.append(messages[0])
    if len(messages) > 1:
        selected.extend(messages[-max(1, max_messages - len(selected)) :])
    deduped = []
    seen = set()
    for message in selected:
        key = id(message)
        if key in seen:
            continue
        seen.add(key)
        content = message.get("content", "")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        short_content, content_compressed = _truncate_text(content, max_message_chars)
        item = {
            "role": message.get("role"),
            "content": short_content,
        }
        if message.get("tool_calls"):
            item["tool_calls_count"] = len(message.get("tool_calls") or [])
        if message.get("name"):
            item["name"] = message.get("name")
        if message.get("tool_call_id"):
            item["tool_call_id"] = message.get("tool_call_id")
        item["compressed"] = content_compressed
        deduped.append(item)
    compressed = len(messages) > len(deduped) or any(item["compressed"] for item in deduped)
    return deduped, compressed


def _summarize_trace_rule(trace: dict, max_chars: int) -> tuple[dict, bool]:
    compact = {
        "conversation_id": trace.get("conversation_id"),
        "status": trace.get("status"),
        "execution_mode": trace.get("execution_mode"),
        "toolset": trace.get("toolset"),
        "tool_rounds_used": trace.get("tool_rounds_used"),
        "llm_call_count": trace.get("llm_call_count"),
        "memory_save": trace.get("memory_save"),
        "warnings": trace.get("warnings"),
        "error": trace.get("error"),
    }
    turns = trace.get("turns")
    if isinstance(turns, list):
        compact["turn_count"] = len(turns)
        compact["turns_preview"] = [
            {
                "turn_index": item.get("turn_index"),
                "status": item.get("status"),
                "tool_calls": item.get("tool_calls"),
                "latency_ms": item.get("latency_ms"),
            }
            for item in turns[:3]
            if isinstance(item, dict)
        ]
    serialized = json.dumps(compact, ensure_ascii=False, indent=2)
    if len(serialized) <= max_chars:
        return compact, False
    compact.pop("turns_preview", None)
    compact["trace_note"] = "trace preview omitted by compression"
    return compact, True


"""

def _extract_json_object(raw_text: str) -> dict:
    text = raw_text.strip()
    # 删除开头和结尾的反引号以及json标识
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("LLM summary did not contain a JSON object")
    candidate = json.loads(text[start : end + 1])
    if not isinstance(candidate, dict):
        raise ValueError("LLM summary JSON must be an object")
    return candidate


def _extract_llm_summary_fields(raw_text: str) -> dict | None:
    '''正则尽量提取answer_summary、key_facts、message_summary、trace_summary 和 open_issues，补齐缺失字段，并标记这是修复后的部分恢复结果'''
    answer_match = re.search(r'"answer_summary"\s*:\s*"((?:[^"\\]|\\.)*)', raw_text, re.S)
    if not answer_match:
        return None
    def clean_json_string(value: str) -> str:
        try:
            return json.loads('"' + value + '"')
        except Exception:
            return value.replace('\\n', '\n').replace('\\"', '"')
    answer_summary = clean_json_string(answer_match.group(1))
    facts = []
    facts_match = re.search(r'"key_facts"\s*:\s*\[(.*?)(?:\]|$)', raw_text, re.S)
    if facts_match:
        for item in re.finditer(r'"((?:[^"\\]|\\.)*)"', facts_match.group(1)):
            facts.append(clean_json_string(item.group(1)))
    message_match = re.search(r'"message_summary"\s*:\s*"((?:[^"\\]|\\.)*)', raw_text, re.S)
    trace_match = re.search(r'"trace_summary"\s*:\s*"((?:[^"\\]|\\.)*)', raw_text, re.S)
    issues = []
    issues_match = re.search(r'"open_issues"\s*:\s*\[(.*?)(?:\]|$)', raw_text, re.S)
    if issues_match:
        for item in re.finditer(r'"((?:[^"\\]|\\.)*)"', issues_match.group(1)):
            issues.append(clean_json_string(item.group(1)))
    return {
        "answer_summary": answer_summary,
        "key_facts": facts or ["LLM 摘要保留了 answer_summary，但 key_facts 未完整生成"],
        "message_summary": clean_json_string(message_match.group(1)) if message_match else "LLM 输出未完整生成 message_summary。",
        "trace_summary": clean_json_string(trace_match.group(1)) if trace_match else "LLM 输出未完整生成 trace_summary。",
        "open_issues": issues,
        "format_repaired": True,
        "partial_json_recovered": True,
    }


_B5_MODEL_CACHE: dict[tuple[str, ...], tuple[Any, Any]] = {}


def _load_b5_model_config(model_config: str | Path) -> tuple[Path, dict]:
    path = Path(model_config).resolve()
    config = read_yaml(path)
    if not isinstance(config, dict):
        raise ValueError("model.yaml must contain an object")
    return path, config


def _b5_dtype_value(torch_module: Any, configured: str) -> Any:
    if configured == "auto":
        return "auto"
    mapping = {
        "bfloat16": torch_module.bfloat16,
        "float16": torch_module.float16,
        "float32": torch_module.float32,
    }
    if configured not in mapping:
        raise ValueError(f"unsupported torch_dtype: {configured}")
    return mapping[configured]


def _b5_model_cache_key(
    model_path: Path,
    tokenizer_path: Path,
    local_only: bool,
    trust_remote_code: bool,
    dtype: Any,
    device_map: Any,
    max_memory: Any,
) -> tuple[str, ...]:
    try:
        device_map_key = json.dumps(device_map, sort_keys=True, separators=(",", ":"))
    except TypeError:
        device_map_key = repr(device_map)
    try:
        max_memory_key = json.dumps(max_memory, sort_keys=True, separators=(",", ":"))
    except TypeError:
        max_memory_key = repr(max_memory)
    return (
        str(model_path),
        str(tokenizer_path),
        str(local_only),
        str(trust_remote_code),
        str(dtype),
        device_map_key,
        max_memory_key,
    )


def _load_b5_model_bundle(
    auto_model: Any,
    auto_tokenizer: Any,
    model_path: Path,
    tokenizer_path: Path,
    local_only: bool,
    trust_remote_code: bool,
    dtype: Any,
    device_map: Any,
    max_memory: Any,
) -> tuple[Any, Any]:
    cache_key = _b5_model_cache_key(
        model_path, tokenizer_path, local_only, trust_remote_code, dtype, device_map, max_memory
    )
    cached = _B5_MODEL_CACHE.get(cache_key)
    if cached is not None:
        print("b5_model_cache=hit", file=sys.stderr, flush=True)
        return cached

    print("b5_model_cache=miss", file=sys.stderr, flush=True)
    tokenizer = auto_tokenizer.from_pretrained(
        str(tokenizer_path),
        local_files_only=local_only,
        trust_remote_code=trust_remote_code,
    )
    model_kwargs = {
        "local_files_only": local_only,
        "trust_remote_code": trust_remote_code,
        "device_map": device_map,
        "max_memory": max_memory,
    }
    if dtype != "auto":
        model_kwargs["torch_dtype"] = dtype
    else:
        model_kwargs["torch_dtype"] = "auto"
    model = auto_model.from_pretrained(str(model_path), **model_kwargs)
    _B5_MODEL_CACHE[cache_key] = (tokenizer, model)
    return tokenizer, model


def _summarize_with_llm(model_config: str, answer: str, messages: list[dict], trace: dict, outdir: str | None, max_input_chars: int, max_new_tokens: int) -> dict:
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise RuntimeError("LLM compression requires transformers and torch") from exc
    # 取模型配置文件
    config_path, config = _load_b5_model_config(model_config)
    model_config_data = config.get("model", {})
    # 配置压缩后最大长度
    generation_config = dict(config.get("generation", {}))
    generation_config["max_new_tokens"] = max_new_tokens
    # 取模型和tokenizer路径
    model_setting = model_config_data.get("model_name_or_path")
    tokenizer_setting = model_config_data.get("tokenizer_name_or_path", model_setting)
    if not isinstance(model_setting, str) or not isinstance(tokenizer_setting, str):
        raise ValueError("model_name_or_path and tokenizer_name_or_path are required")
    # 解析为绝对路径
    model_path = resolve_from_file(model_setting, config_path)
    tokenizer_path = resolve_from_file(tokenizer_setting, config_path)
    dtype = _b5_dtype_value(torch, str(model_config_data.get("torch_dtype", "auto")))
    # 加载模型和tokenizer
    tokenizer, model = _load_b5_model_bundle(
        AutoModelForCausalLM,
        AutoTokenizer,
        model_path,
        tokenizer_path,
        bool(model_config_data.get("local_files_only", True)),
        bool(model_config_data.get("trust_remote_code", False)),
        dtype,
        model_config_data.get("device_map", "auto"),
        model_config_data.get("max_memory"),
    )
    # final_answer messages trace 作为模型输入
    source = {
        "final_answer": answer,
        "messages": messages,
        "trace": trace,
    }
    source_text = json.dumps(source, ensure_ascii=False, indent=2)
    if len(source_text) > max_input_chars:
        raise ValueError(
            f"LLM compression input is {len(source_text)} chars, exceeding "
            f"compression.llm.max_input_chars={max_input_chars}; increase the limit or use a larger-context local Qwen model"
        )
    source_truncated = False
    prompt_messages = [
        {
            "role": "system",
            "content": (
                "你是 Agent memory 压缩器。请把一次 Agent 运行记录压缩成可长期保存的中文记忆摘要。"
                "必须只输出一个 JSON 对象，不要 Markdown，不要代码块。JSON 字段必须包含："
                "answer_summary 字符串、key_facts 字符串数组、message_summary 字符串、"
                "trace_summary 字符串、open_issues 字符串数组。摘要要保留结论、实现内容、关键参数、工具调用结果和后续风险。"
            ),
        },
        {
            "role": "user",
            "content": "请压缩以下 Agent 运行记录：\n" + source_text,
        },
    ]
    # 聊天消息转换成模型输入 token
    # 调用 tokenizer 的 apply_chat_template()。把 OpenAI 风格的 messages 列表，按 tokenizer 自带的 chat template 拼好
    inputs = tokenizer.apply_chat_template(
        prompt_messages, # 聊天消息列表
        tokenize=True,  # 直接 tokenize
        add_generation_prompt=True, # prompt 末尾加上“该助手开始回答”的提示
        return_tensors="pt",  # 返回 PyTorch tensor
        return_dict=True, 
        enable_thinking=False, # 不要让模型生成额外的思考过程
    )
    # 输入放到模型设备上
    device = next(model.parameters()).device # 取第一个参数
    inputs = inputs.to(device)
    # 记录 prompt 的 token 长度。后面解码时只取模型新生成的部分
    input_length = inputs["input_ids"].shape[-1] 
    with torch.no_grad():
        generated = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=bool(generation_config.get("do_sample", False)),
        )
    raw_text = tokenizer.decode(generated[0][input_length:], skip_special_tokens=True)
    parse_error = None
    try:
        # 清理首尾内容，保存成dict
        summary = _extract_json_object(raw_text)
        required = ["answer_summary", "key_facts", "message_summary", "trace_summary", "open_issues"]
        missing = [name for name in required if name not in summary]
        if missing:
            raise ValueError("LLM summary missing fields: " + ", ".join(missing))
        summary["format_repaired"] = False # 没有产生错误
    except Exception as exc:
        parse_error = {"type": type(exc).__name__, "message": str(exc)}
        cleaned = raw_text.strip()
        if not cleaned:
            raise
        # 从非标准文本里恢复字段
        recovered = _extract_llm_summary_fields(cleaned)
        if recovered is not None:
            summary = recovered
            summary["parse_error"] = parse_error
        else:
            raise ValueError("LLM summary output is not valid recoverable JSON") from exc
    if outdir:
        output_dir = Path(outdir)
        write_json(
            {
                "raw_text": raw_text,
                "summary": summary,
                "source_truncated": source_truncated,
                "parse_error": parse_error,
            },
            output_dir / "memory_llm_summary.json",
        )
    summary["source_truncated"] = source_truncated # 传给 LLM 或用于摘要的原始内容是被截断过
    return summary



# Post-LLM truncation is disabled; oversized Qwen summaries now fail explicitly.
"""
def _enforce_summary_budget(summary_payload: dict, max_doc_chars: int) -> dict:
    compact = dict(summary_payload)
    answer_limit = max(240, min(500, max_doc_chars // 3))
    message_limit = max(220, min(420, max_doc_chars // 4))
    trace_limit = max(180, min(320, max_doc_chars // 5))
    compact["answer_summary"] = _truncate_text(str(compact.get("answer_summary", "")), answer_limit)[0]
    compact["message_summary"] = _truncate_text(str(compact.get("message_summary", "")), message_limit)[0]
    compact["trace_summary"] = _truncate_text(str(compact.get("trace_summary", "")), trace_limit)[0]
    key_facts = compact.get("key_facts") or []
    open_issues = compact.get("open_issues") or []
    compact["key_facts"] = [str(item)[:160] for item in key_facts[:5]]
    compact["open_issues"] = [str(item)[:160] for item in open_issues[:3]]
    return compact

"""

def _build_compressed_memory_markdown(title: str, memory_id: str, conversation_id: str, now: str, summary_payload: dict, report: dict) -> str:
    ''' Qwen 生成的摘要写成 markdown'''
    # 取关键事实和遗留问题。
    key_facts = summary_payload.get("key_facts") or []
    open_issues = summary_payload.get("open_issues") or []

    key_facts_text = "\n".join(f"- {item}" for item in key_facts) if key_facts else "- 无"
    open_issues_text = "\n".join(f"- {item}" for item in open_issues) if open_issues else "- 无"
    return (
        f"# {title}\n\n"
        f"- memory_id: `{memory_id}`\n"
        f"- conversation_id: `{conversation_id}`\n"
        f"- created_or_updated_at: `{now}`\n"
        f"- compressed: `true`\n"
        f"- compression_method: `{report['method']}`\n\n"
        "## Final Answer Summary\n\n"
        f"{summary_payload.get('answer_summary', '')}\n\n"
        "## Key Facts\n\n"
        f"{key_facts_text}\n\n"
        "## Message Summary\n\n"
        f"{summary_payload.get('message_summary', '')}\n\n"
        "## Trace Summary\n\n"
        f"{summary_payload.get('trace_summary', '')}\n\n"
        "## Open Issues\n\n"
        f"{open_issues_text}\n\n"
        "## Compression Report\n\n```json\n"
        f"{json.dumps(report, ensure_ascii=False, indent=2)}\n```\n"
    )


def _compress_memory_document(config_path: str, title: str, memory_id: str, conversation_id: str, now: str, answer: str, messages: list[dict], trace: dict, raw_markdown: str, outdir: str | None, model_config_path: str | None = None) -> tuple[str, dict]:
    # 读取配置，并计算原始 memory markdown 长度
    cfg = _compression_config(config_path)
    original_chars = len(raw_markdown)
    # 初始化压缩报告
    base_report = {
        "enabled": cfg["enabled"],
        "method": "none",
        "original_chars": original_chars,
        "saved_chars": original_chars,
        "compressed": False,
        "reason": "within_limit",
        "llm_error": None,
    }
    # 没启用压缩 / method 是 none / 原文没超过 max_doc_chars
    if not cfg["enabled"] or cfg["method"] == "none" or original_chars <= cfg["max_doc_chars"]:
        return raw_markdown, base_report
    # 读取 LLM 配置
    llm_cfg = dict(cfg["llm"])
    if model_config_path:
        llm_cfg["model_config"] = model_config_path
    if not llm_cfg.get("enabled"):
        raise ValueError("LLM-only compression requires memory.compression.llm.enabled=true")
    if not llm_cfg.get("model_config"):
        raise ValueError("LLM-only compression requires memory.compression.llm.model_config")
    try:
        summary_payload = _summarize_with_llm(
            llm_cfg["model_config"],
            answer,
            messages,
            trace,
            outdir,
            llm_cfg["max_input_chars"],
            llm_cfg["max_new_tokens"],
        )
    except Exception as exc:
        raise RuntimeError("local Qwen memory compression failed; rule/truncation fallback is disabled") from exc
    # 更新压缩报告，说明这次确实用了 LLM 压缩
    report = dict(base_report)
    report.update(
        {
            "method": "llm",
            "compressed": True,
            "reason": "exceeds_max_doc_chars",
            "max_doc_chars": cfg["max_doc_chars"],
            "llm_error": None,
        }
    )
    #  把 Qwen 生成的结构化摘要拼成 markdown
    markdown = _build_compressed_memory_markdown(title, memory_id, conversation_id, now, summary_payload, report)
    report["budget_enforced"] = False
    if len(markdown) > cfg["max_doc_chars"]:
        raise ValueError(
            f"local Qwen summary produced {len(markdown)} chars, exceeding "
            f"compression.max_doc_chars={cfg['max_doc_chars']}; increase max_doc_chars or tighten the LLM prompt"
        )
    report["saved_chars"] = len(markdown)
    markdown = _build_compressed_memory_markdown(title, memory_id, conversation_id, now, summary_payload, report)
    return markdown, report


# The automatic memory-update/merge extension is intentionally disabled for now.
# Kept as commented source so the remaining active extensions are only:
# keyword retrieval, vector retrieval, and memory compression.
"""
def _update_config(config_path: str | Path) -> dict:
    path = Path(config_path).resolve()
    config = read_yaml(path)
    memory = config.get("memory", {}) if isinstance(config, dict) else {}
    raw = memory.get("update", {}) if isinstance(memory, dict) else {}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("memory.update must be an object")
    strategy = raw.get("strategy", "keyword")
    if strategy not in {"keyword", "vector", "auto"}:
        raise ValueError("memory.update.strategy must be keyword, vector, or auto")
    top_k = raw.get("top_k", 3)
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
        raise ValueError("memory.update.top_k must be a positive integer")
    min_keyword_score = raw.get("min_keyword_score", 8)
    if not isinstance(min_keyword_score, (int, float)) or isinstance(min_keyword_score, bool) or min_keyword_score < 0:
        raise ValueError("memory.update.min_keyword_score must be a non-negative number")
    min_vector_similarity = raw.get("min_vector_similarity", 0.66)
    if not isinstance(min_vector_similarity, (int, float)) or isinstance(min_vector_similarity, bool):
        raise ValueError("memory.update.min_vector_similarity must be a number")
    conflict_policy = raw.get("conflict_policy", "prefer_new")
    if conflict_policy not in {"prefer_new", "keep_both", "manual_review"}:
        raise ValueError("memory.update.conflict_policy must be prefer_new, keep_both, or manual_review")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "strategy": strategy,
        "top_k": top_k,
        "min_keyword_score": float(min_keyword_score),
        "min_vector_similarity": float(min_vector_similarity),
        "same_conversation_always_update": bool(raw.get("same_conversation_always_update", True)),
        "include_global_candidates": bool(raw.get("include_global_candidates", False)),
        "conflict_policy": conflict_policy,
        "max_added_lines": int(raw.get("max_added_lines", 18)),
        "min_topic_overlap": int(raw.get("min_topic_overlap", 2)),
    }


def _conversation_user_text(messages: list[dict], max_chars: int = 1200) -> str:
    chunks = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", ""))
        content = message.get("content", "")
        if role in {"user", "human", "assistant", "tool"} and isinstance(content, str):
            chunks.append(content)
    text = "\n".join(chunks)
    return _truncate_text(text, max_chars)[0]


def _build_update_query(answer: str, messages: list[dict], trace: dict) -> str:
    # Update detection should be driven by semantic conversation content, not trace counters.
    parts = [answer[:1200], _conversation_user_text(messages)]
    return "\n".join(part for part in parts if part).strip()




def _topic_keywords(text: str) -> set[str]:
    generic = {
        "memory", "update", "状态", "已完成", "未完成", "说明", "任务", "记录", "当前", "新增", "能力",
        "系统", "自动", "判断", "保存", "不同", "主题", "独立", "旧", "新", "内容", "信息", "根据",
        "应该", "可以", "成功", "失败", "完成", "模块", "项目", "conversation", "status", "success",
        "trace", "messages", "answer", "final", "用户", "assistant", "role", "content", "json",
        "call", "count", "id", "llm", "rounds", "tool", "used", "conv", "conversation", "true", "false",
        "root", "siton", "tmp", "pub", "assignment",
    }
    words = set()
    for keyword in extract_keywords(text):
        normalized = keyword.lower() if re.fullmatch(r"[A-Za-z0-9_.-]+", keyword) else keyword
        if normalized in generic:
            continue
        if normalized.isdigit() or re.fullmatch(r"\d+[a-z]?", normalized):
            continue
        if len(normalized) <= 1:
            continue
        words.add(normalized)
    return words


def _candidate_topic_overlap(query: str, candidate_text: str) -> tuple[int, list[str]]:
    query_words = _topic_keywords(query)
    candidate_words = _topic_keywords(candidate_text)
    overlap = sorted(query_words & candidate_words)
    return len(overlap), overlap


def _candidate_document_text(paths: dict, index: dict, memory_id: str) -> str:
    metadata = index.get(memory_id)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("path"), str):
        return ""
    try:
        document_path = _resolve_memory_document(paths["root"], metadata["path"])
    except ValueError:
        return ""
    if not document_path.is_file():
        return ""
    return read_text(document_path)

def _candidate_allowed(candidate: dict, save_type: str, new_memory_id: str) -> bool:
    candidate_type = candidate.get("memory_type")
    candidate_id = candidate.get("memory_id")
    if candidate_id == new_memory_id:
        return True
    return candidate_type == save_type


def _find_update_candidate(config_path: str, save_type: str, conversation_id: str, memory_id: str, query: str, cfg: dict) -> dict:
    paths = _memory_paths(config_path)
    index = _read_index(paths["index"])
    existing = index.get(memory_id)
    if cfg["same_conversation_always_update"] and isinstance(existing, dict):
        return {
            "should_update": True,
            "memory_id": memory_id,
            "score": None,
            "strategy": "same_conversation",
            "reason": "same conversation_id already has a memory document",
            "retrieval": None,
        }
    use_global = bool(cfg["include_global_candidates"] or save_type == "global")
    retrievals = []
    best = None
    strategies = [cfg["strategy"]] if cfg["strategy"] != "auto" else ["keyword", "vector"]
    for strategy in strategies:
        try:
            if strategy == "keyword":
                retrieval = search_memory_topk(config_path, query, cfg["top_k"], use_global)
                threshold = cfg["min_keyword_score"]
            else:
                retrieval = search_memory_vector_topk(config_path, query, cfg["top_k"], use_global)
                threshold = cfg["min_vector_similarity"]
        except Exception as exc:
            retrievals.append({"strategy": strategy, "error": {"type": type(exc).__name__, "message": str(exc)}})
            continue
        retrievals.append({"strategy": strategy, "result": retrieval})
        for item in retrieval.get("retrieval_results", []):
            if not _candidate_allowed(item, save_type, memory_id):
                continue
            score = float(item.get("score", 0))
            if score < threshold:
                continue
            candidate_text = _candidate_document_text(paths, index, item["memory_id"])
            topic_overlap, overlap_keywords = _candidate_topic_overlap(query, candidate_text)
            if topic_overlap < cfg["min_topic_overlap"]:
                continue
            if best is None or score > float(best.get("score", -1)):
                best = {
                    "should_update": True,
                    "memory_id": item["memory_id"],
                    "score": score,
                    "strategy": strategy,
                    "reason": f"{strategy} score {score} >= threshold {threshold}; topic_overlap {topic_overlap} >= {cfg['min_topic_overlap']}",
                    "topic_overlap": topic_overlap,
                    "overlap_keywords": overlap_keywords,
                    "retrieval": retrieval,
                }
    if best is not None:
        best["retrieval_attempts"] = retrievals
        return best
    return {
        "should_update": False,
        "memory_id": None,
        "score": None,
        "strategy": cfg["strategy"],
        "reason": "no related memory exceeded update threshold",
        "retrieval_attempts": retrievals,
    }


def _normalize_memory_line(line: str) -> str:
    lowered = line.strip().lower()
    lowered = re.sub(r"[`*_#>\-\s]+", "", lowered)
    lowered = re.sub(r"[，。！？、,.!?;；:：()（）\[\]{}<>《》'\"“”/\\|]+", "", lowered)
    return lowered


def _content_lines_for_merge(markdown: str) -> list[str]:
    lines = []
    in_code = False
    for raw in markdown.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if not line or in_code:
            continue
        if line.startswith("#") or line.startswith("- memory_id:") or line.startswith("- created_or_updated_at:"):
            continue
        if line in {"[内容已压缩]", "- 无"}:
            continue
        lines.append(line)
    return lines


def _extract_key_value_facts(text: str) -> dict[str, str]:
    facts = {}
    patterns = [
        r"(?:^|[\n\-•])\s*([A-Za-z0-9_./\-\u4e00-\u9fff ]{2,30})\s*[:：]\s*([^\n。；;]{1,160})",
        r"([A-Za-z0-9_./\-\u4e00-\u9fff ]{2,30})\s*(?:是|为)\s*([^\n。；;]{1,160})",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            key = re.sub(r"\s+", " ", match.group(1).strip(" -`*_\"'“”"))
            value = match.group(2).strip(" -`*_\"'“”")
            if len(key) < 2 or len(value) < 1:
                continue
            skip_keys = {
                "http",
                "https",
                "json",
                "content",
                "memory_id",
                "conversation_id",
                "created_or_updated_at",
                "matched_memory_id",
                "new_candidate_memory_id",
                "match_strategy",
                "match_score",
                "match_reason",
            }
            if key.lower() in skip_keys:
                continue
            facts.setdefault(key, value)
    return facts


def _detect_memory_conflicts(old_content: str, new_content: str, policy: str) -> list[dict]:
    old_facts = _extract_key_value_facts(old_content)
    new_facts = _extract_key_value_facts(new_content)
    conflicts = []
    for key, old_value in old_facts.items():
        if key not in new_facts:
            continue
        new_value = new_facts[key]
        if _normalize_memory_line(old_value) == _normalize_memory_line(new_value):
            continue
        conflicts.append(
            {
                "type": "field_conflict",
                "topic": key,
                "old": old_value,
                "new": new_value,
                "policy": policy,
                "status": "resolved" if policy == "prefer_new" else "needs_review",
            }
        )
    topics = [
        "关键词检索",
        "向量检索",
        "memory 压缩",
        "自动摘要",
        "模型下载",
        "B5 第 2 个拓展点",
        "B5 第 3 个拓展点",
        "B5 第 4 个拓展点",
    ]
    negative = ["未完成", "失败", "无法", "不能", "没有", "报错", "不可用"]
    positive = ["已完成", "成功", "可以", "通过", "已下载", "可用", "完成"]
    def topic_line(content: str, topic: str) -> str:
        for line in content.splitlines():
            if topic in line:
                return line.strip()
        return ""

    for topic in topics:
        old_line = topic_line(old_content, topic)
        new_line = topic_line(new_content, topic)
        if not old_line or not new_line:
            continue
        old_negative = any(word in old_line for word in negative)
        old_positive = any(word in old_line for word in positive)
        new_negative = any(word in new_line for word in negative)
        new_positive = any(word in new_line for word in positive)
        if (old_negative and new_positive) or (old_positive and new_negative):
            conflicts.append(
                {
                    "type": "status_conflict",
                    "topic": topic,
                    "old": old_line,
                    "new": new_line,
                    "policy": policy,
                    "status": "resolved" if policy == "prefer_new" else "needs_review",
                }
            )
    deduped = []
    seen = set()
    for item in conflicts:
        key = (item["type"], item["topic"], item["old"], item["new"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _merge_memory_markdown(old_content: str, new_content: str, now: str, matched_memory_id: str, new_memory_id: str, match: dict, cfg: dict) -> tuple[str, dict]:
    old_norms = {_normalize_memory_line(line) for line in _content_lines_for_merge(old_content)}
    added_lines = []
    seen = set(old_norms)
    for line in _content_lines_for_merge(new_content):
        norm = _normalize_memory_line(line)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        added_lines.append(line)
        if len(added_lines) >= cfg["max_added_lines"]:
            break
    conflicts = _detect_memory_conflicts(old_content, new_content, cfg["conflict_policy"])
    if added_lines:
        added_text = "\n".join(f"- {line}" for line in added_lines)
    else:
        added_text = "- 无新增信息；新内容与旧 memory 基本重复。"
    if conflicts:
        conflict_text = "\n".join(
            f"- topic: {item['topic']} | type: {item['type']} | old: {item['old']} | new: {item['new']} | policy: {item['policy']} | status: {item['status']}"
            for item in conflicts
        )
    else:
        conflict_text = "- 未检测到明确冲突。"
    report = {
        "operation": "updated",
        "matched_memory_id": matched_memory_id,
        "new_candidate_memory_id": new_memory_id,
        "match_strategy": match.get("strategy"),
        "match_score": match.get("score"),
        "match_reason": match.get("reason"),
        "added_line_count": len(added_lines),
        "conflict_count": len(conflicts),
        "conflict_policy": cfg["conflict_policy"],
        "conflicts": conflicts,
    }
    update_block = (
        f"\n\n## Merged Updates\n\n"
        f"### Update {now}\n\n"
        f"- matched_memory_id: `{matched_memory_id}`\n"
        f"- new_candidate_memory_id: `{new_memory_id}`\n"
        f"- match_strategy: `{match.get('strategy')}`\n"
        f"- match_score: `{match.get('score')}`\n"
        f"- match_reason: {match.get('reason')}\n\n"
        f"{added_text}\n\n"
        f"## Conflict Notes\n\n"
        f"### Update {now}\n\n"
        f"{conflict_text}\n\n"
        f"## Update Report\n\n```json\n{json.dumps(report, ensure_ascii=False, indent=2)}\n```\n"
    )
    merged = old_content.rstrip() + update_block
    merged = re.sub(r"- created_or_updated_at: `[^`]+`", f"- created_or_updated_at: `{now}`", merged, count=1)
    return merged, report


def _maybe_update_existing_memory(config_path: str, save_type: str, conversation_id: str, memory_id: str, title: str, summary: str, new_markdown: str, answer: str, messages: list[dict], trace: dict, now: str, outdir: str | None) -> dict | None:
    cfg = _update_config(config_path)
    if not cfg["enabled"]:
        return None
    query = _build_update_query(answer, messages, trace)
    if not query:
        return None
    match = _find_update_candidate(config_path, save_type, conversation_id, memory_id, query, cfg)
    if not match.get("should_update"):
        if outdir:
            write_json(match, Path(outdir) / "memory_update_detection.json")
        return None
    paths = _memory_paths(config_path)
    index = _read_index(paths["index"])
    matched_id = match["memory_id"]
    metadata = index.get(matched_id)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("path"), str):
        return None
    document_path = _resolve_memory_document(paths["root"], metadata["path"])
    old_content = read_text(document_path)
    merged_markdown, merge_report = _merge_memory_markdown(old_content, new_markdown, now, matched_id, memory_id, match, cfg)
    write_text(merged_markdown, document_path)
    created_at = metadata.get("created_at", now)
    metadata.update(
        {
            "memory_id": matched_id,
            "memory_type": metadata.get("memory_type", save_type),
            "title": metadata.get("title", title),
            "summary": summary,
            "path": metadata["path"],
            "conversation_id": metadata.get("conversation_id", conversation_id),
            "created_at": created_at,
            "updated_at": now,
            "last_update_operation": "auto_merge",
        }
    )
    index[matched_id] = metadata
    write_json(index, paths["index"])
    result = {
        "status": "success",
        "operation": "updated",
        "memory_id": matched_id,
        "new_candidate_memory_id": memory_id,
        "memory_type": metadata.get("memory_type", save_type),
        "conversation_id": metadata.get("conversation_id", conversation_id),
        "title": metadata.get("title", title),
        "summary": summary,
        "path": metadata["path"],
        "index_path": Path(paths["index"]).name,
        "created_at": created_at,
        "updated_at": now,
        "update_detection": match,
        "merge_report": merge_report,
    }
    if outdir:
        output_dir = Path(outdir)
        write_json(result, output_dir / "saved_memory.json")
        write_json(result, output_dir / "memory_update_report.json")
        append_jsonl(
            {"timestamp": now, "operation": "update", "status": "success", "memory_id": matched_id, "new_candidate_memory_id": memory_id},
            output_dir / "memory_log.jsonl",
        )
    return result


"""

def _safe_conversation_id(conversation_id: str) -> str:
    '''避免路径穿越'''
    if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", conversation_id):
        raise ValueError("conversation_id may only contain letters, numbers, dot, underscore, and hyphen")
    return conversation_id


def save_memory(
    config_path: str,
    conversation_id: str,
    save_type: str,
    messages_path: str,
    trace_path: str,
    answer_path: str,
    outdir: str | None = None,
    model_config_path: str | None = None,
) -> dict:
    conversation_id = _safe_conversation_id(conversation_id)
    if save_type not in {"conversation", "global"}:
        raise ValueError("save_type must be conversation or global")
    paths = _memory_paths(config_path) # 解析 memory 根目录、global 目录、conversation 目录、索引路径等
    messages = read_json(messages_path)
    trace = read_json(trace_path)
    answer = read_text(answer_path).strip()
    if not isinstance(messages, list) or not isinstance(trace, dict):
        raise ValueError("messages must be an array and trace must be an object")
    now = now_iso()
    memory_id = f"mem_{save_type}_{conversation_id}"
    target_dir = paths["conversations"] if save_type == "conversation" else paths["global"]
    relative_dir = "conversations" if save_type == "conversation" else "global"
    target_path = Path(target_dir) / f"{conversation_id}.md"
    relative_path = f"{relative_dir}/{conversation_id}.md"
    title = f"{save_type.title()} {conversation_id}"
    summary = answer[:200]
    markdown = (
        f"# {title}\n\n"
        f"- memory_id: `{memory_id}`\n"
        f"- conversation_id: `{conversation_id}`\n"
        f"- created_or_updated_at: `{now}`\n\n"
        "## Final Answer\n\n"
        f"{answer}\n\n"
        "## Messages\n\n```json\n"
        f"{json.dumps(messages, ensure_ascii=False, indent=2)}\n```\n\n"
        "## Trace\n\n```json\n"
        f"{json.dumps(trace, ensure_ascii=False, indent=2)}\n```\n"
    )
    markdown, compression_report = _compress_memory_document(
        config_path,
        title,
        memory_id,
        conversation_id,
        now,
        answer,
        messages,
        trace,
        markdown,
        outdir,
        model_config_path,
    )
    # Automatic memory update/merge is disabled; only keyword retrieval,
    # vector retrieval, and compression remain active.
    update_result = None
    """
    if update_result is not None:
        update_result["source_paths"] = {
            "messages": str(messages_path),
            "trace": str(trace_path),
            "answer": str(answer_path),
        }
        update_result["compressed"] = compression_report["compressed"]
        update_result["compression_report"] = compression_report
        if outdir:
            output_dir = Path(outdir)
            write_json(update_result, output_dir / "saved_memory.json")
            write_json(update_result, output_dir / "memory_update_report.json")
        return update_result
    """

    write_text(markdown, target_path)
    index = _read_index(paths["index"])
    existing = index.get(memory_id, {})
    created_at = existing.get("created_at", now)
    index[memory_id] = {
        "memory_id": memory_id,
        "memory_type": save_type,
        "title": title,
        "summary": summary,
        "path": relative_path,
        "conversation_id": conversation_id,
        "created_at": created_at,
        "updated_at": now,
    }
    write_json(index, paths["index"])
    result = {
        "status": "success",
        "operation": "created",
        "memory_id": memory_id,
        "memory_type": save_type,
        "conversation_id": conversation_id,
        "title": title,
        "summary": summary,
        "path": relative_path,
        "index_path": Path(paths["index"]).name,
        "created_at": created_at,
        "updated_at": now,
        "source_paths": {
            "messages": str(messages_path),
            "trace": str(trace_path),
            "answer": str(answer_path),
        },
        "compressed": compression_report["compressed"],
        "compression_report": compression_report,
    }
    if outdir:
        output_dir = Path(outdir)
        write_json(result, output_dir / "saved_memory.json")
        append_jsonl(
            {"timestamp": now, "operation": "save", "status": "success", "memory_id": memory_id},
            output_dir / "memory_log.jsonl",
        )
    return result

# use_global_memory 不同数值解析
def parse_bool(value: str) -> bool:
    lowered = value.lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    raise argparse.ArgumentTypeError("expected true or false")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Select or save local memory documents.")
    parser.add_argument("--config", required=True)
    parser.add_argument("--select_memory_ids", nargs="*")
    parser.add_argument("--use_global_memory", type=parse_bool)
    parser.add_argument("--query")
    parser.add_argument("--retrieval_mode", choices=["keyword", "vector"])
    parser.add_argument("--top_k", type=int, default=3)
    parser.add_argument("--min_score", type=int, default=1)
    parser.add_argument("--min_keyword_hits", type=int)
    parser.add_argument("--save_type", choices=["conversation", "global"])
    parser.add_argument("--save_input_path")
    parser.add_argument("--model_config")
    parser.add_argument("--outdir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        # 转为绝对路径
        config_path = resolve_cli_path(args.config)
        outdir = resolve_cli_path(args.outdir)
        if args.save_type or args.save_input_path:
            if not args.save_type or not args.save_input_path:
                raise ValueError("--save_type and --save_input_path must be provided together")
            input_path = resolve_cli_path(args.save_input_path)
            payload = read_json(input_path) # 解析输入json文件
            if payload.get("save_type") != args.save_type:
                raise ValueError("CLI save_type must match memory_save_input.json")
            base = input_path.parent # messages_path、trace_path、answer_path 都会相对这个目录解析
            result = save_memory( 
                str(config_path), # memory.yaml
                payload["conversation_id"], # 会话id
                args.save_type, # conv/global
                str((base / payload["messages_path"]).resolve()), # 对话内容
                str((base / payload["trace_path"]).resolve()), # 调用记录
                str((base / payload["answer_path"]).resolve()), # 最终答案
                str(outdir), # 输出目录
                str(resolve_cli_path(args.model_config)) if args.model_config else None, # 压缩模型参数
            )
            print(outdir / "saved_memory.json")
        else:
            if args.select_memory_ids is None and args.use_global_memory is None and not args.retrieval_mode: # 至少选择一种加载模式
                raise ValueError("select mode requires --select_memory_ids, --use_global_memory, or --retrieval_mode")
            retrieval = None
            selected_memory_ids = args.select_memory_ids or []
            load_global_memory = bool(args.use_global_memory)
            if args.retrieval_mode == "keyword":
                retrieval = search_memory_topk( 
                    str(config_path), # memory.yaml
                    args.query or "",
                    args.top_k, 
                    bool(args.use_global_memory),
                    args.min_score, # 最低分
                    args.min_keyword_hits, # 最少命中次数
                )
                retrieved_ids = [item["memory_id"] for item in retrieval["retrieval_results"]]
                selected_memory_ids = list(dict.fromkeys(retrieved_ids + selected_memory_ids)) # 保持顺序去重
                load_global_memory = False
            elif args.retrieval_mode == "vector": 
                retrieval = search_memory_vector_topk(str(config_path), args.query or "", args.top_k, bool(args.use_global_memory))
                retrieved_ids = [item["memory_id"] for item in retrieval["retrieval_results"]]
                selected_memory_ids = list(dict.fromkeys(retrieved_ids + selected_memory_ids)) # 保持顺序去重
                load_global_memory = False
            result = load_memory( # !!!
                str(config_path), # memory.yaml
                selected_memory_ids, # id
                load_global_memory,
                args.query,
                str(outdir),
                retrieval, # 传入检索结果，selected_memory.json 里看到检索细节
            )
            print(outdir / "selected_memory.json")
        return 0
    except Exception as exc:
        print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main()) # 返回值作为退出码
