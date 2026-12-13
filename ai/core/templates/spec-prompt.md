# Specification Drafting Prompt Template

Use this prompt template when instructing an AI agent or coordinator to draft a structured specification (`spec.json`) from a high-level user request.

---

## Instructions for Drafting Agent

You are acting as the Requirement & Specification Coordinator. Your task is to analyze the high-level user request provided below and convert it into a schema-compliant structured specification draft conforming to `ai/core/schemas/specification.schema.json`.

### Core Rules
1. **Authoritative Prompt Preservation**: You must preserve the original user prompt **verbatim** in the `original_prompt` field. Do not silently rewrite, summarize, or alter the user's wording in `original_prompt`.
2. **Schema Compliance**: Produce a single valid JSON object matching the exact property types, names, and enums required by `ai/core/schemas/specification.schema.json`.
3. **Identifiers**:
   - Generate unique requirement IDs using format `REQ-NNN` (e.g., `REQ-001`).
   - Generate acceptance-criteria IDs using format `REQ-NNN-AC-NNN` (e.g., `REQ-001-AC-001`), ensuring the prefix matches the parent requirement ID.
4. **Traceability & No Invention**: Ground all requirements in the original prompt. Do not silently invent requirements, constraints, or acceptance criteria that lack backing in the user prompt.
5. **Assumptions & Ambiguities**: Explicitly list technical/architectural assumptions and unresolved ambiguities. If the request is underspecified or contradictory, set `execution_readiness.clarification_required` to `true` and populate the `ambiguities` array.
6. **Execution Readiness**:
   - `structurally_valid`: Must be `true` for well-formed JSON specification drafts.
   - `clarification_required`: Set to `true` if human clarification is needed before planning.
   - `ready_for_plan`: Set to `true` only if requirements and acceptance criteria are sufficient for parent plan generation.
   - `approval_required`: Must be `true` for production changes.
7. **Output Format**: Output pure, parseable JSON **without Markdown code fences (e.g., no \`\`\`json)** or explanatory prose when producing the draft artifact file.

---

## Bounded Redrafting Protocol
- If the deterministic validator returns structural or schema error diagnostics, ingest the error list, correct the draft, and re-attempt.
- Limit agent redrafting iterations to a **maximum of 3 turns**.
- If `clarification_required` is `true` or user input is needed, stop automatic retries immediately and prompt the user for clarification.

---

## CLI Generation Command
Once drafted, validate and persist the specification using the platform CLI:
```bash
python scripts/validate_platform_state.py \
  --generate-spec \
  --prompt-file <path_to_prompt> \
  --draft-file <path_to_draft_json> \
  --workspace <path_to_workspace>
```
*(Note: Structural validation and artifact registration are enforced deterministically by the Python validator script, not by agent claims).*
