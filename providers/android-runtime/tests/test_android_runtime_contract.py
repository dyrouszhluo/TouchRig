import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
PROVIDER_DIR = REPO_ROOT / "providers" / "android-runtime"
EXAMPLE_DIR = REPO_ROOT / "examples" / "android-lab"


class AndroidRuntimeContractTests(unittest.TestCase):
    def test_no_wrapper_binaries(self):
        for root in (PROVIDER_DIR, EXAMPLE_DIR):
            for path in root.rglob("*"):
                self.assertNotEqual(path.name, "gradle-wrapper.jar")
                self.assertNotEqual(path.name, "gradlew")
                self.assertNotEqual(path.name, "gradlew.bat")

    def test_core_has_no_android_imports(self):
        core_kt = list((PROVIDER_DIR / "core" / "src").rglob("*.kt"))
        self.assertGreaterEqual(len(core_kt), 2)
        for path in core_kt:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("import android.", text, f"Found android import in {path.name}")
            self.assertNotIn("org.junit", text, f"Found junit import in {path.name}")

    def test_versions_and_no_third_party_deps(self):
        settings = (EXAMPLE_DIR / "settings.gradle.kts").read_text(encoding="utf-8")
        self.assertIn('id("com.android.application") version "8.7.3"', settings)
        self.assertIn('id("org.jetbrains.kotlin.android") version "2.0.21"', settings)

        app_build = (EXAMPLE_DIR / "app" / "build.gradle.kts").read_text(encoding="utf-8")
        self.assertIn("compileSdk = 35", app_build)
        self.assertIn("minSdk = 26", app_build)
        self.assertIn("JavaVersion.VERSION_17", app_build)
        self.assertIn('applicationId = "dev.apploop.androidlab"', app_build)
        self.assertIn('debugImplementation(project(":android"))', app_build)
        self.assertNotIn("implementation(", app_build)

    def test_release_and_main_have_no_runtime_kit_references(self):
        for sub in ("main", "release"):
            for path in (EXAMPLE_DIR / "app" / "src" / sub).rglob("*.kt"):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("dev.apploop.runtime", text, f"Unexpected runtime import in {sub}/{path.name}")

    def test_internet_permission_is_debug_only(self):
        for module in (EXAMPLE_DIR / "app", PROVIDER_DIR / "android"):
            for variant in ("main", "release"):
                manifest = module / "src" / variant / "AndroidManifest.xml"
                if manifest.exists():
                    self.assertNotIn("android.permission.INTERNET", manifest.read_text(encoding="utf-8"))
        debug = EXAMPLE_DIR / "app" / "src" / "debug" / "AndroidManifest.xml"
        self.assertIn('android:name="android.permission.INTERNET"', debug.read_text(encoding="utf-8"))

    def test_required_ui_resource_ids_and_manifest(self):
        layout = (EXAMPLE_DIR / "app" / "src" / "main" / "res" / "layout" / "activity_main.xml").read_text(encoding="utf-8")
        for res_id in ("loginButton", "profileButton", "logoutButton", "signedInIndicator"):
            self.assertIn(f"@+id/{res_id}", layout)

        manifest = (EXAMPLE_DIR / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn('android:name=".MainActivity"', manifest)

    def test_bridge_opt_in_and_protocol_markers(self):
        bridge = (
            PROVIDER_DIR
            / "android"
            / "src"
            / "main"
            / "kotlin"
            / "dev"
            / "apploop"
            / "runtime"
            / "android"
            / "AndroidRuntimeBridge.kt"
        ).read_text(encoding="utf-8")
        self.assertIn('"apploopRuntime"', bridge)
        self.assertIn('"AppLoopRuntime"', bridge)
        self.assertIn('"request.json"', bridge)
        self.assertIn('"response.json"', bridge)
        self.assertIn('"ready.json"', bridge)
        self.assertIn("import org.json.JSONObject", bridge)

    def test_no_host_absolute_paths_in_sources(self):
        pattern = re.compile(r"/Users/|/home/|C:\\\\")
        for root in (PROVIDER_DIR, EXAMPLE_DIR):
            for path in root.rglob("*"):
                # AGP stores host paths in intermediate manifest merges. Check
                # the portable sources, including resources and Gradle scripts.
                relative = path.relative_to(root)
                if ({"build", ".gradle", ".kotlin", ".idea"} & set(relative.parts)
                        or path.name == "local.properties"):
                    continue
                if path.is_file() and path.suffix in {".kt", ".kts", ".xml", ".properties", ".md"}:
                    text = path.read_text(encoding="utf-8")
                    self.assertIsNone(pattern.search(text), f"Found absolute path in {path.name}")


if __name__ == "__main__":
    unittest.main()
