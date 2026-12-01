# Marine CAD Read Facade Batch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reuse the existing bounded FileIPC batch entity read in `cad_read_facade.query_entities` for geometry projections while preserving provenance, active-drawing checks, result identity, and fallback behavior.

**Architecture:** Keep `cad_read_facade` as the existing read owner. Add one internal raw-projection helper and an optional batch path for selected entities whose count fits the existing 64-handle provider bound. Clients without `entity_get_many` retain the current per-entity path.

**Tech Stack:** Python 3.11, pytest, existing `cad_read_facade`, `FileIPCLiveMCPClient`, and `entity-get-many` FileIPC command.

**Spec:** `D:/Cad agent temp/marine-parallel-execution-20261130/drawing-query-batches-09-16/QUICK_BATCH_BENCHMARK_DH2607_LONGITUDINAL_20261202.md` and the current Marine acceleration goal.

## Global Constraints

- Preserve the current DARA/candidate binding and active drawing identity checks.
- Preserve `MAX_QUERY_RESULT_COUNT`, `MAX_QUERY_RESULT_BYTES`, projection validation, and result hashes.
- Use the existing optional `entity_get_many` capability. Do not add a transport, cache, pipeline, or new engine.
- Use batching only for at most 64 selected entities. Use the existing per-entity path above that bound or when the method is absent.
- Preserve `ENTITY_IDENTITY_MISMATCH`, `ENTITY_FIELD_UNAVAILABLE`, `DRAWING_IDENTITY_MISMATCH`, and all current refusal codes.
- Keep `MARINE=NOT_ADMITTED`, `CNC=HOLD`, source drawings and sealed holdouts unchanged.

## Review Focus

- Geometry projection through a batch provider must preserve the same fields and identity checks as individual reads.
- A provider without `entity_get_many` must retain the current behavior.
- Active drawing drift before and after the batch must still be rejected.
- A malformed batch record must fail closed with the existing facade error categories.
- Results must remain deterministic and hash-identical when the provider returns records in a different order.

---

### Task 1: Add batch projection to `cad_read_facade`

**Files:**
- Modify: `cad_agent/cad_read_facade.py`
- Test: `tests/test_cad_agent_cad_read_facade.py`

**Interfaces:**
- Consumes: optional `client.entity_get_many(entity_ids)` from the existing FileIPC client.
- Produces: the existing `query_entities` result contract with reduced provider calls for bounded geometry queries.

- [ ] **Step 1: Write the failing batch facade test**

  Add a client with `entity_get_many` that returns the selected records in reverse order and a test asserting one batch call, no per-entity calls, canonical output order, and the same geometry projection.

- [ ] **Step 2: Run the focused facade tests and confirm RED**

  Run `py -3.11 -m pytest tests/test_cad_agent_cad_read_facade.py -q`. Expected failure is that `query_entities` still calls individual `entity_get`.

- [ ] **Step 3: Implement the minimal optional batch path**

  Add a helper that projects already-read raw records using the existing field whitelist and base-identity checks. In `query_entities`, use one identity check before and after `entity_get_many` when the selected count is at most 64. Map batch records by case-folded handle and project in the existing sorted selection order. Keep the current individual path for other cases.

- [ ] **Step 4: Run focused and affected tests**

  Run `py -3.11 -m pytest tests/test_cad_agent_cad_read_facade.py tests/test_cad_agent_drawing_query.py mcp_integration_lib/tests/test_mcp_dispatch_contract.py -q` and `git diff --check`.

- [ ] **Step 5: Record evidence**

  Record the existing Luna 2 quick-batch timing as context, the focused call-count result, native runtime status, and the exact write-set. Do not claim live facade speedup unless a live FileIPC session is run.
