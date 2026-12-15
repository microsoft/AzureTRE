"""Regression checks for Terraform input variables that contain credentials."""

import re
import unittest
from pathlib import Path


VARIABLE_START = re.compile(r'^\s*variable\s+"([^"]+)"\s*\{')
SENSITIVE_TRUE = re.compile(r"^\s*sensitive\s*=\s*true\s*(?:#.*|//.*)?$")
SECRET_NAME = re.compile(r"(?:password|secret)", re.IGNORECASE)


def _block_end(source: str, opening_brace: int) -> int:
    """Find a block's closing brace, ignoring braces in HCL comments and strings."""
    depth = 0
    quote = False
    escaped = False
    line_comment = False
    block_comment = False
    index = opening_brace

    while index < len(source):
        char = source[index]
        following = source[index + 1] if index + 1 < len(source) else ""

        if line_comment:
            if char == "\n":
                line_comment = False
        elif block_comment:
            if char == "*" and following == "/":
                block_comment = False
                index += 1
        elif quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = False
        elif char == '"':
            quote = True
        elif char == "#" or (char == "/" and following == "/"):
            line_comment = True
            if char == "/":
                index += 1
        elif char == "/" and following == "*":
            block_comment = True
            index += 1
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index

        index += 1

    raise ValueError("Unclosed Terraform block")


def _sensitive_variable_errors(source: str, path: Path) -> list[str]:
    errors = []
    for match in VARIABLE_START.finditer(source):
        name = match.group(1)
        if not SECRET_NAME.search(name):
            continue

        opening_brace = source.find("{", match.start(), match.end())
        closing_brace = _block_end(source, opening_brace)
        body = source[opening_brace + 1 : closing_brace]
        if not any(SENSITIVE_TRUE.match(line) for line in body.splitlines()):
            errors.append(f"{path}: variable {name!r} must set sensitive = true")

    return errors


def _terraform_files(repository_root: Path):
    for directory in (repository_root / "core", repository_root / "templates", repository_root / "devops"):
        yield from directory.rglob("*.tf")


class TerraformSensitiveVariablesTests(unittest.TestCase):
    def test_secret_variable_without_sensitive_is_reported(self):
        source = 'variable "api_client_secret" {\n  type = string\n}\n'
        self.assertEqual(
            _sensitive_variable_errors(source, Path("example.tf")),
            ["example.tf: variable 'api_client_secret' must set sensitive = true"],
        )

    def test_sensitive_secret_variable_passes(self):
        source = 'variable "vm_password" {\n  sensitive = true\n}\n'
        self.assertEqual(_sensitive_variable_errors(source, Path("example.tf")), [])

    def test_all_repository_secret_variables_are_sensitive(self):
        repository_root = Path(__file__).resolve().parents[2]
        errors = []
        for terraform_file in _terraform_files(repository_root):
            errors.extend(
                _sensitive_variable_errors(terraform_file.read_text(encoding="utf-8"), terraform_file)
            )
        self.assertFalse(errors, "\n".join(errors))


if __name__ == "__main__":
    unittest.main()
