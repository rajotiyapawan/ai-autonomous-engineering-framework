# Sample Android App Build and Verification

- **Full Unit Verification** (requires installed JDK, Android SDK, and Gradle wrapper):
  ```bash
  ./gradlew :app:testDebugUnitTest
  ```
- **Targeted Class Test**:
  ```bash
  ./gradlew :app:testDebugUnitTest --tests com.example.androidsample.GreetingFormatterTest
  ```
- **Build Serialization**: Enabled via `verification.build_serialization` (`gradle_build_lock`) to avoid concurrent Gradle daemon lock contention across parallel worktrees.
