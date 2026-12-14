#!/usr/bin/env python3
"""Regression tests for translation coverage across merged Android resources."""

import tempfile
import unittest
from pathlib import Path

import find_untranslated_strings as scanner


STRINGS = '''<string name="call">Call</string>
<plurals name="calls"><item quantity="other">%d calls</item></plurals>
<string-array name="accounts"><item>Account</item></string-array>'''


class TranslationCoverageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Translator")
        self.git("config", "user.email", "translator@example.test")
        self.write("README", "Test project\n")
        self.base = self.commit()

    def git(self, *args):
        return scanner.git(self.project, *args).strip()

    def write(self, path, text):
        target = self.project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def resources(self, root, locale="values", contents=STRINGS, filename="strings.xml"):
        self.write(f"{root}/{locale}/{filename}", f"<resources>{contents}</resources>")

    def commit(self):
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def missing(self, root="feature/res"):
        return scanner.TranslationCoverage(self.project).missing(
            root + "/values/strings.xml", ("string", "call"), [], 5,
        )

    def test_relocated_translations_in_both_scan_modes(self):
        self.write("Android.bp", '''android_app {
            name: "App",
            resource_dirs: ["feature/res", "app/res"],
        }''')
        self.resources("feature/res")
        self.resources("feature/res", "values-pl")
        added = self.commit()
        # Translations moved in the working tree must count without a commit.
        (self.project / "feature/res/values-pl/strings.xml").unlink()
        self.resources("app/res", "values-pl", filename="cm_strings.xml")
        self.assertEqual([], scanner.analyze_missing_translations(
            self.project, self.base, max_examples=5,
        ))
        self.assertEqual([], scanner.analyze_missing_translations_for_commits(
            self.project, [added], max_examples=5,
        ))
        self.resources("app/res", "values-de", '<string name="other">Andere</string>')
        for findings in (
            scanner.analyze_missing_translations(self.project, self.base, max_examples=5),
            scanner.analyze_missing_translations_for_commits(self.project, [added], max_examples=5),
        ):
            self.assertEqual({"string", "plurals", "string-array"},
                             {finding.resource_type for finding in findings})
            for finding in findings:
                self.assertEqual(["values-de"], finding.missing_examples)
                self.assertEqual(2, finding.total_locales)
                self.assertEqual(1, finding.present_locales)

    def test_unrelated_test_apk_does_not_supply_translations(self):
        self.write("Android.bp", '''android_app {
            resource_dirs: ["feature/res", "app/res"],
        }''')
        self.write("tests/Android.bp", 'android_test { resource_dirs: ["res"], }')
        self.resources("feature/res")
        self.resources("app/res", "values-pl", '<string name="other">Inne</string>')
        self.resources("tests/res", "values-pl")
        self.assertEqual(["values-pl"], self.missing()[0].missing_examples)

    def test_shared_root_does_not_merge_independent_apps(self):
        self.write("Android.bp", '''
            android_app { name: "A", resource_dirs: ["feature/res", "a/res"], }
            android_app { name: "B", resource_dirs: ["feature/res", "b/res"], }
        ''')
        self.resources("feature/res")
        self.resources("a/res", "values-pl")
        self.resources("b/res", "values-pl", '<string name="other">Inne</string>')
        findings = self.missing()
        self.assertEqual(1, len(findings))
        self.assertEqual(("b/res", "feature/res"), findings[0].resource_roots)
        self.assertEqual(["values-pl"], findings[0].missing_examples)

    def test_unknown_build_layout_keeps_roots_separate(self):
        self.resources("feature/res")
        self.resources("other/res", "values-pl")
        self.assertEqual(0, self.missing()[0].total_locales)
        self.write("Android.bp", '''
            android_app { resource_dirs: ["feature/res"] + extra_resources, }
        ''')
        self.assertEqual(0, self.missing()[0].total_locales)

    def test_nested_build_paths_are_relative_to_build_file(self):
        self.write("app/Android.bp", '''android_app {
            resource_dirs: ["feature/res", "res"],
        }''')
        self.resources("app/feature/res")
        self.resources("app/res", "values-pl")
        self.assertEqual([], self.missing("app/feature/res"))

    def test_non_locale_qualifiers_are_not_languages(self):
        self.resources("feature/res")
        for directory in ("values-night", "values-h320dp", "values-w520dp-h260dp-land",
                          "values-car", "values-v34", "values-mcc310-mnc004"):
            self.resources("feature/res", directory)
        locales, _ = scanner.build_locale_cache(self.project, "feature/res")
        self.assertEqual(set(), locales)

    def test_qualified_translation_does_not_cover_all_configurations(self):
        self.resources("feature/res")
        self.resources("feature/res", "values-fr-night")
        self.resources("feature/res", "values-mcc310-fr")
        self.resources("feature/res", "values-fr", '<string name="other">Autre</string>')
        finding = self.missing()[0]
        self.assertEqual(1, finding.total_locales)
        self.assertEqual(["values-fr"], finding.missing_examples)
        self.resources("feature/res", "values-fr")
        self.assertEqual([], self.missing())

    def test_region_and_script_locales(self):
        for directory in ("values-es-rMX", "values-b+sr+Latn", "values-ast-rES",
                          "values-b+es+419", "values-zh-rTW"):
            with self.subTest(directory=directory):
                self.assertEqual(directory, scanner.locale_values_dir(directory))
                self.assertEqual(directory, scanner.locale_values_dir(directory + "-land"))

    def test_blueprint_comments_strings_and_conditionals(self):
        self.assertEqual([["one/res", "two/res"], ["nested/res"]],
                         scanner.literal_resource_lists('''
            // android_app { resource_dirs: ["fake/res"], }
            /* resource_dirs: ["also_fake/res"], */
            android_app {
                name: "Braces { and // inside strings}",
                resource_dirs: ["one/res", /* comment */ "two/res"],
                product_variables: {
                    debuggable: { resource_dirs: ["debug/res"], },
                },
            }
            android_app { resource_dirs: variable_resources, }
            android_app { resource_dirs: ["partial/res"] + more, }
            android_app_defaults { resource_dirs: ["defaults/res"], }
            android_library { resource_dirs: ["nested/res"] }
        '''))

    def test_missing_group_is_reported_as_merged_coverage(self):
        self.write("Android.bp", '''android_app {
            resource_dirs: ["feature/res", "app/res"],
        }''')
        self.resources("feature/res")
        self.resources("app/res", "values-pl", '<string name="other">Inne</string>')
        result = scanner.ProjectResult(str(self.project), "HEAD", "test", 1, [], self.missing())
        report = scanner.format_result(result, None)
        self.assertIn("missing 1/1 locales in 2 merged resource dirs", report)
        self.assertIn("resource dirs: app/res, feature/res", report)


if __name__ == "__main__":
    unittest.main()
