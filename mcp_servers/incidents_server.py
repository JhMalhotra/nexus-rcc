"""
MCP server: historical incident search (RAG).

Hybrid retrieval over past resolved incidents: TF-IDF over free text
(summary/title) fused with exact alarm-code overlap (alarm codes are
identifiers, not prose -- embeddings/TF-IDF alone are weak at exact-match
retrieval on codes, so we score them separately and combine).
"""
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from mcp.server.fastmcp import FastMCP
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from data.incident_history import INCIDENT_HISTORY

mcp = FastMCP("nexus-incidents")

_corpus_texts = [f"{h['title']}. {h['summary']}" for h in INCIDENT_HISTORY]
_vectorizer = TfidfVectorizer(stop_words="english")
_tfidf_matrix = _vectorizer.fit_transform(_corpus_texts)


def _alarm_code_overlap_score(query_codes: list[str], hist_codes: list[str]) -> float:
    if not query_codes or not hist_codes:
        return 0.0
    qs, hs = set(query_codes), set(hist_codes)
    return len(qs & hs) / len(qs | hs)  # Jaccard


@mcp.tool()
def search_incidents(query_text: str, alarm_codes: list[str] = None, top_k: int = 3) -> dict:
    """
    Hybrid search over historical resolved incidents. query_text is a free-
    text description of the current situation (e.g. mechanism hypothesis);
    alarm_codes is the list of alarm codes observed in the current incident,
    used for exact-match boosting alongside the semantic text similarity.
    Returns the top_k most similar past incidents with their confirmed root
    cause type and resolution.
    """
    alarm_codes = alarm_codes or []
    q_vec = _vectorizer.transform([query_text])
    text_sims = cosine_similarity(q_vec, _tfidf_matrix)[0]

    scored = []
    for i, hist in enumerate(INCIDENT_HISTORY):
        code_sim = _alarm_code_overlap_score(alarm_codes, hist["alarm_codes"])
        # weight code overlap higher -- exact alarm-code match is a stronger
        # signal than prose similarity for this domain
        combined = 0.4 * text_sims[i] + 0.6 * code_sim
        scored.append((combined, text_sims[i], code_sim, hist))

    scored.sort(key=lambda x: -x[0])
    results = []
    for combined, text_sim, code_sim, hist in scored[:top_k]:
        results.append({
            "incident_id": hist["id"],
            "title": hist["title"],
            "root_cause_type": hist["root_cause_type"],
            "resolution": hist["resolution"],
            "combined_score": round(float(combined), 3),
            "text_similarity": round(float(text_sim), 3),
            "alarm_code_overlap": round(float(code_sim), 3),
        })
    return {"query": query_text, "results": results}


@mcp.tool()
def get_incident(incident_id: str) -> dict:
    """Fetch full details of a specific historical incident by ID."""
    for h in INCIDENT_HISTORY:
        if h["id"] == incident_id:
            return h
    return {"error": f"incident {incident_id} not found"}


if __name__ == "__main__":
    mcp.run()
