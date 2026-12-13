# Sample Android App Conventions

- **Language**: Kotlin (`jvmTarget = "17"`, `compileSdk = 35`)
- **Dependencies**: Managed via version catalog `gradle/libs.versions.toml`.
- **Static & Object Mocks**: Any test calling `mockkStatic(...)`, `mockkObject(...)`, or `mockkConstructor(...)` MUST invoke `unmockkAll()` inside `@After` (enforced via `validation_adapters.static_mock_cleanup`).
