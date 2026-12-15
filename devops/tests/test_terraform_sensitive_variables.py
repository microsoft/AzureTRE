"""Regression checks for Terraform input variables that contain credentials."""

import re
import unittest
from pathlib import Path


VARIABLE_START = re.compile(r'^\s*variable\s+"([^"]+)"\s*\{', re.MULTILINE)
SENSITIVE_TRUE = re.compile(r"^\s*sensitive\s*=\s*true\s*$")
SECRET_NAME = re.compile(r"(?:password|secret)", re.IGNORECASE)
HEREDOC_START = re.compile(r"<<-?\s*([A-Za-z_][A-Za-z0-9_-]*)")


def _mask_hcl_comments_and_strings(source: str) -> str:
    """Replace HCL comments and string contents with spaces, preserving newlines."""
    masked = list(source)

    def blank(start: int, end: int) -> None:
        for position in range(start, end):
            if masked[position] not in "\r\n":
                masked[position] = " "

    index = 0
    while index < len(source):
        if source[index] == '"':
            start = index
            index += 1
            escaped = False
            while index < len(source):
                char = source[index]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    index += 1
                    break
                index += 1
            blank(start, index)
        elif source[index] == "#" or source.startswith("//", index):
            start = index
            newline = source.find("\n", index)
            index = len(source) if newline == -1 else newline
            blank(start, index)
        elif source.startswith("/*", index):
            start = index
            end = source.find("*/", index + 2)
            index = len(source) if end == -1 else end + 2
            blank(start, index)
        elif source.startswith("<<", index):
            match = HEREDOC_START.match(source, index)
            if match:
                header_end = source.find("\n", match.end())
                if header_end != -1:
                    delimiter = match.group(1)
                    terminator = re.search(
                        rf"(?m)^[ \t]*{re.escape(delimiter)}[ \t]*\r?$",
                        source[header_end + 1 :],
                    )
                    if terminator:
                        start = index
                        index = header_end + 1 + terminator.end()
                        blank(start, index)
                    else:
                        index = match.end()
                else:
                    index = match.end()
            else:
                index += 1
        else:
            index += 1

    return "".join(masked)


def _block_end(active_source: str, opening_brace: int) -> int:
    """Find a block's closing brace in source with comments and strings masked."""
    depth = 0
    for index in range(opening_brace, len(active_source)):
        if active_source[index] == "{":
            depth += 1
        elif active_source[index] == "}":
            depth -= 1
            if depth == 0:
                return index

    raise ValueError("Unclosed Terraform block")


def _has_top_level_sensitive_true(body: str) -> bool:
    active_body = _mask_hcl_comments_and_strings(body)
    depth = 0
    for line in active_body.splitlines():
        if depth == 0 and SENSITIVE_TRUE.fullmatch(line):
            return True
        depth += line.count("{") - line.count("}")
    return False


def _sensitive_variable_errors(source: str, path: Path) -> list[str]:
    errors = []
    active_source = _mask_hcl_comments_and_strings(source)
    for match in VARIABLE_START.finditer(source):
        keyword_start = match.start() + match.group(0).find("variable")
        if active_source[keyword_start : keyword_start + len("variable")] != "variable":
            continue

        name = match.group(1)
        if not SECRET_NAME.search(name):
            continue

        opening_brace = source.find("{", match.start(), match.end())
        if active_source[opening_brace] != "{":
            continue
        closing_brace = _block_end(active_source, opening_brace)
        body = source[opening_brace + 1 : closing_brace]
        if not _has_top_level_sensitive_true(body):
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

    def test_secret_variable_after_another_declaration_is_checked(self):
        source = (
            'variable "region" {\n  type = string\n}\n'
            'variable "api_client_secret" {\n  type = string\n}\n'
        )
        self.assertEqual(
            _sensitive_variable_errors(source, Path("example.tf")),
            ["example.tf: variable 'api_client_secret' must set sensitive = true"],
        )

    def test_commented_out_sensitive_setting_is_reported(self):
        source = (
            'variable "api_client_secret" {\n'
            '  /*\n  sensitive = true\n  */\n'
            '}\n'
        )
        self.assertEqual(
            _sensitive_variable_errors(source, Path("example.tf")),
            ["example.tf: variable 'api_client_secret' must set sensitive = true"],
        )

    def test_sensitive_text_in_a_string_is_not_a_setting(self):
        source = 'variable "api_client_secret" {\n  description = "sensitive = true"\n}\n'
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
