# Code Review Fix Instructions

Please fix the following code quality issues across 4 files. Read each file first, apply fixes, then verify syntax with `python3 -c "import ast; ast.parse(open('FILEPATH').read())"`.

---

## 1. services/rerank_service.py

1. Extract duplicate fallback sort logic into `_fallback_sort(self, documents, top_n)` method. Lines 79-82, 94-97, 124-128, 132-136 have the same code.

2. In fallback paths, avoid mutating the input documents list directly. Use a copy or add rerank_score without modifying originals.

3. Create self._client = httpx.AsyncClient(timeout=30.0) in __init__ and reuse it, instead of creating a new client on every rerank() call.

4. Add defensive check for `isinstance(data.get("output"), dict)` before accessing .get("results").

---

## 2. services/vector_search_service.py

1. CRITICAL: Fix `_parse_query_response` metadata parsing (around line 530-539). Current code does `metadata.replace("'", '"')` before json.loads(), which is incorrect. Fix: try json.loads() first without replace. If that fails, try ast.literal_eval(). If both fail, keep as-is.

2. In `search_textbook` fallback path (line ~376), the filter `not c.get("metadata",{}).get("source","").startswith("gaokao")` should be more precise - check for exact source values.

3. In `search_gaokao`, extract the duplicate docs construction code (lines ~323-332 and ~348-357) into a helper method.

---

## 3. services/tools/knowledge_tools.py

1. Fix f-string nested quote issue around line 315: `f"摘要: {summary[:200]}{"..." if len(summary) > 200 else ""}"` - this breaks on Python 3.11. Extract the ternary to a variable first.

2. Update `_format_kb_results` lib_map to include "gaokao" and "textbook" as new source values.

3. Add a logger.warning when `index` parameter is ignored in knowledge_search (when source is not "public").

---

## 4. scripts/migrate_gaokao_index.py

1. Fix `IsTruncated` check on line ~84: change `resp.get("IsTruncated") == "false"` to `not resp.get("IsTruncated") or resp.get("IsTruncated") == "false"` to handle both string and boolean returns.

2. Move `import json` from inside try blocks (lines ~232, ~381) to the top of the file.

3. Use the `GAOKAO_SOURCES` constant (line 36) instead of hardcoded string checks in line ~197.

4. Merge `_fallback_migrate_batch` and `_fallback_textbook_migrate_batch` into one method since they are 95% identical.

---

After all fixes, verify syntax for each modified file.