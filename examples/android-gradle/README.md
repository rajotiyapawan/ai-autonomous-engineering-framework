# Sample Android / Gradle App (Integration Example)

A minimal Android Gradle Kotlin DSL project demonstrating how an Android application integrates with the **AI Autonomous Engineering Framework**, including Gradle build serialization and opt-in validation adapters.

## Layout

- `settings.gradle.kts`, `build.gradle.kts`, `gradle/libs.versions.toml`, `app/build.gradle.kts` — Standard Android Gradle Kotlin DSL build configuration (`production_config_files`)
- `app/src/main/kotlin/com/example/androidsample/GreetingFormatter.kt` — Sample Kotlin source (`production_paths: ["app/src/main/"]`)
- `app/src/test/kotlin/com/example/androidsample/GreetingFormatterTest.kt` — JUnit4 + MockK unit test demonstrating `@After` static-mock teardown (`test_paths: ["*/src/test*"]`)
- `ai/project/config.json` — Configures `./gradlew :app:testDebugUnitTest`, `build_serialization`, `testing_guide_path`, `static_mock_cleanup`, and `compilation_error_detection`

## Adoption Commands

From an Android repository that includes `./gradlew` (initialized with `git init -b main`):

```bash
python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py --target-repo .
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
python3 -B scripts/validate_platform_state.py --repo-root .
```

> **Note on Toolchain Execution**: Running `./gradlew :app:testDebugUnitTest` requires an installed JDK, Android SDK, and Gradle wrapper (`gradlew`). Contract validation, platform governance checks, and MockK static-cleanup validation execute purely with Python 3.
