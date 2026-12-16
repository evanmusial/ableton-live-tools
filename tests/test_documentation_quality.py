"""Regression checks for production and maintenance-script docstrings.

This test parses source as syntax trees rather than importing production modules.
It enforces the minimum documentation contract for every class and synchronous
or asynchronous function in src/ and scripts/, including nested callbacks.
It does not measure how well comments explain behavior; human review supplies
that part. Test files and the coverage hook are outside its automatic scan.
"""

import ast
from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
# The baseline scans only direct .py children of these two production/tooling
# folders. Adding a new nested package would require extending this inventory;
# the test is not a recursive repository-wide documentation audit.
DOCUMENTED_DIRECTORIES = (REPO_ROOT / "src", REPO_ROOT / "scripts")
DEFINITION_TYPES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


class DocumentationQualityTests(unittest.TestCase):
    """Guard the basic documentation shape without prescribing comment volume.

    A passing result means declarations have docstrings and punctuated summaries.
    It is deliberately narrower than a comprehensive maintainer-documentation pass:
    accuracy, completeness, and useful inline explanations require separate review.
    """

    def test_production_definitions_have_concise_docstrings(self):
        """Require module/declaration docstrings with complete first-line summaries.

        AST traversal includes nested helpers, so parser callbacks cannot lose their
        contracts unnoticed. Collect all failures before asserting to give a maintainer
        one actionable list, with source-relative paths and current line numbers.
        The historical test name says concise, but no maximum length is enforced.
        """
        failures = []

        for directory in DOCUMENTED_DIRECTORIES:
            for path in sorted(directory.glob("*.py")):
                relative_path = path.relative_to(REPO_ROOT)
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                module_docstring = ast.get_docstring(tree)

                if not module_docstring:
                    failures.append(f"{relative_path}: missing module docstring")

                # Walking syntax avoids executing CLI guards or filesystem/database readers.
                # Line numbers are diagnostic labels, not fixed expectations in assertions.
                for node in ast.walk(tree):
                    if not isinstance(node, DEFINITION_TYPES):
                        continue

                    docstring = ast.get_docstring(node)
                    location = f"{relative_path}:{node.lineno} {node.name}"

                    if not docstring:
                        failures.append(f"{location}: missing docstring")
                        continue

                    # Only the first line is the summary contract. Additional paragraphs may be as
                    # long as needed to explain ownership, sequencing, and safe modification points.
                    summary = docstring.splitlines()[0].strip()
                    if not summary.endswith((".", "!", "?")):
                        failures.append(
                            f"{location}: summary must end with punctuation"
                        )

        self.assertEqual(failures, [], "\n" + "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
