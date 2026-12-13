# Project Testing & Mocking Guide

Optional project-specific reference for mocking, test doubles, dependency injection overrides, and deterministic test setup.
To make this guide mandatory during governance validation, set `"testing_guide_path": "ai/project/testing-guide.md"` in `ai/project/config.json`.

## Verified Patterns

### 1. `<Dependency / Global State Name>`
- **Symptom**: `<What fails when unmocked or unisolated>`
- **Recommended Pattern**: `<Verified setup and teardown pattern>`
- **Cleanup Requirement**: `<Any global/static state teardown rules>`
