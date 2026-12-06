"""从实际检索选中上下文生成私有聊天引用投影。"""

from hashlib import sha256

from core.runtime.retrieval_evaluation import install_retrieval_evaluation_collector, reset_retrieval_evaluation_collector


async def capture_chat_citations(stream, chat, run_id, collector):
    try:
        while True:
            token = install_retrieval_evaluation_collector(collector)
            try:
                event = await anext(stream, None)
            finally:
                reset_retrieval_evaluation_collector(token)
            if event is None:
                break
            if event.kind == "terminal":
                _, _, snapshots = collector.envelope()
                projected = {}
                for snapshot in snapshots:
                    selected = {item.citation_id: item for item in snapshot.selected_items}
                    for citation in snapshot.citations:
                        item = selected.get(citation.citation_id)
                        if item is None or item.context_content_hash != citation.context_content_hash:
                            continue
                        key = sha256(citation.citation_id.encode()).hexdigest()[:24]
                        if len(projected) >= 12 and key not in projected:
                            break
                        label = citation.display_label.replace("\\", "/").rsplit("/", 1)[-1]
                        projected[key] = {
                            "id": key, "document_id": sha256(citation.document_id.encode()).hexdigest()[:24],
                            "chunk_id": sha256(citation.chunk_id.encode()).hexdigest()[:24],
                            "label": label[:120], "page": citation.page, "excerpt": item.text[:1000],
                        }
                if projected:
                    await chat.save_citations(run_id, list(projected.values()))
            yield event
    finally:
        await stream.aclose()
