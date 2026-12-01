# Marine Batched Entity Read Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reduce bounded Marine drawing-query transport calls by reading selected entity geometry in one existing FileIPC exchange while preserving current query results, binding, and fail-closed behavior.

**Architecture:** Extend the existing FileIPC dispatcher and `FileIPCLiveMCPClient` with one bounded `entity-get-many` command. The existing `drawing_query.query_entities` owner will use that method when available and retain its current per-entity fallback for other clients and legacy providers. No new transport, cache, pipeline, or control plane is introduced.

**Tech Stack:** Python 3.11, AutoLISP, pytest, existing FileIPC client and drawing-query owners.

**Spec:** `D:/Cad agent temp/marine-autonomous-drawing-acceleration/LS2615SD_R3_LARGE_DXF_BASELINE_20261201.json` and the current Marine acceleration directive in the active chat.

## Global Constraints

- GitHub `main` is canonical and current at `42e55e9867433288350b098e60f9e1d9c4ad81c4` with tree `35247c8bdec7234d5ad2678c68433dc8c7340fbf`.
- Reuse the existing FileIPC transport and current `mcp_client.py`, `mcp_dispatch.lsp`, and `cad_agent.drawing_query` owners.
- Keep the command bounded to at most `MAX_QUERY_HANDLES` handles and preserve the existing 64 KiB query-result limit.
- Preserve claim-bound secure mode, active-drawing binding, source provenance, registry binding, and final identity checks.
- Preserve `KeyError` to `NOT_FOUND` semantics and registry-bound missing-entity refusal.
- Do not add Rust, Cavalier Contours, a new engine, cache, pipeline, transport, or control plane.
- Do not modify source drawings, AutoCAD production state, Marine admission, CNC status, or sealed holdouts.

## Review Focus

- A provider without `entity_get_many` must retain the current per-entity behavior. Test the fallback path.
- A batch provider returning a missing registry-bound handle must fail closed. Test the existing binding refusal.
- Batch results returned in a different order must be normalized to the canonical requested-handle order. Test deterministic output.
- A batch response with wrong handle or wrong entity identity must be rejected. Test identity validation.
- Secure claim-bound FileIPC must include the new command in the same request/result envelope. Test dispatcher/client command coverage.

---

### Task 1: Add bounded FileIPC entity batch read

**Files:**
- Modify: `mcp_integration_lib/mcp_dispatch.lsp`
- Modify: `mcp_integration_lib/mcp_client.py`
- Test: `mcp_integration_lib/tests/test_mcp_dispatch_contract.py`

**Interfaces:**
- Consumes: existing FileIPC request/result envelope and `entity-get` geometry serializer.
- Produces: `FileIPCLiveMCPClient.entity_get_many(entity_ids: Sequence[str]) -> list[dict[str, Any]]` and the dispatcher command `entity-get-many`.

- [ ] **Step 1: Write the failing contract test**

  Add assertions that the canonical dispatcher defines `mcp-op-entity-get-many`, that the allowed FileIPC command set contains `entity-get-many`, and that `FileIPCLiveMCPClient.entity_get_many` dispatches one request with a bounded `entity_ids` parameter.

- [ ] **Step 2: Run the focused contract test and confirm RED**

  Run `py -3.11 -m pytest mcp_integration_lib/tests/test_mcp_dispatch_contract.py -q`. Expected failure is the missing command/method.

- [ ] **Step 3: Implement the minimal dispatcher/client command**

  Refactor the existing entity serialization into the smallest local helper needed by `entity-get` and `entity-get-many`. Validate a non-empty list of hexadecimal handles, cap it at `MAX_QUERY_HANDLES`, preserve request order only as an input convenience, omit missing entities from the payload, and return a list under `entities`. Keep all work read-only.

- [ ] **Step 4: Run the focused contract test and confirm GREEN**

  Run the same command and require PASS with no unrelated changes.

- [ ] **Step 5: Run the existing FileIPC focused tests**

  Run `py -3.11 -m pytest mcp_integration_lib/tests/test_mcp_dispatch_contract.py mcp_integration_lib/tests/test_mcp_client.py -q` when the second test path exists. Record `NOT_FOUND` for any path absent and run the available focused roots.

### Task 2: Reuse the batch command in the provenance-bound drawing query

**Files:**
- Modify: `cad_agent/drawing_query.py`
- Test: `tests/test_cad_agent_drawing_query.py`

**Interfaces:**
- Consumes: optional `entity_get_many` method from Task 1, with the current `entity_get` method as fallback.
- Produces: identical `ENTITY_QUERY_RESULT_SCHEMA_VERSION` results with fewer provider exchanges when the batch method is available.

- [ ] **Step 1: Write the failing query regression test**

  Extend the recording client with an `entity_get_many` method that records one call and returns entities in reverse order. Add a test for 64 geometry handles asserting one batch call, zero individual `entity_get` calls, canonical output order, and the same result validation. Add a provider without the method and assert the existing per-handle fallback remains.

- [ ] **Step 2: Run the focused query test and confirm RED**

  Run `py -3.11 -m pytest tests/test_cad_agent_drawing_query.py -q`. Expected failure is that the implementation still makes individual `entity_get` calls.

- [ ] **Step 3: Implement the minimal batch-aware query path**

  Call `entity_get_many` only after selector resolution and only when it is callable. Validate every returned record with the same `_entity_record` path and map records by case-folded handle. Emit `NOT_FOUND` for absent unbound handles and refuse absent registry-bound handles exactly as today. Keep the existing per-handle path for clients without the optional method.

- [ ] **Step 4: Run the focused query tests and confirm GREEN**

  Run `py -3.11 -m pytest tests/test_cad_agent_drawing_query.py -q` and require PASS.

- [ ] **Step 5: Run the affected owner tests and repository checks**

  Run `py -3.11 -m pytest tests/test_cad_agent_drawing_query.py tests/test_cad_agent_cad_read_facade.py mcp_integration_lib/tests/test_mcp_dispatch_contract.py -q`, then `git diff --check`. Run the canonical verifier only if the changed boundary is accepted by its current instructions.

## Completion Evidence

- Record baseline call counts from the bounded 8/32/64-handle workload, including `runtime=NOT_RUN` for native FileIPC if no isolated AutoCAD session is available.
- Record focused test commands and exact results.
- Record the production write-set and whether batch capability was actually used by a live AutoCAD session. Do not claim live speedup when native runtime evidence is unavailable.
- Keep Marine `NOT_ADMITTED`, CNC `HOLD`, and sealed holdouts unchanged.
