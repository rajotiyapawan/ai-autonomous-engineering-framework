# Android Testing & Mocking Guide

1. Keep unit tests under `app/src/test/kotlin/...` deterministic with explicit `@After` cleanup.
2. Whenever using `mockkObject(...)`, `mockkStatic(...)`, or `mockkConstructor(...)`, always clean up inside `@After fun tearDown() { unmockkAll() }` so mock state never leaks across tests.
3. Run targeted class tests during iteration and finish with `./gradlew :app:testDebugUnitTest` before marking work complete.
