"""Regression checks for Terraform input variables that contain credentials."""

import re
import unittest
from pathlib import Path

SECRET_NAME = re.compile(r"(?:password|secret)", re.IGNORECASE)
VARIABLE_KEYWORD = re.compile(r"\bvariable\b")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
SENSITIVE_TRUE = re.compile(r"^\s*sensitive\s*=\s*true\s*$")
HEREDOC_START = re.compile(r"<<-?\s*([A-Za-z_][A-Za-z0-9_-]*)")


def _consume_quoted_template(source: str, start: int) -> int:
    """Return the position after a quoted HCL template, including interpolations."""
    index = start + 1
    while index < len(source):
        if source[index] == "\\":
            index += 2
        elif source.startswith("$" + "$" + "{", index) or source.startswith("%" * 2 + "{", index):
            index += 3
        elif source.startswith("$" + "{", index) or source.startswith("%" + "{", index):
            index = _consume_interpolation(source, index + 2)
        elif source[index] == '"':
            return index + 1
        else:
            index += 1
    return index


def _consume_interpolation(source: str, start: int) -> int:
    """Return the position after a template interpolation expression."""
    depth = 1
    index = start
    while index < len(source):
        if source.startswith("<<", index):
            heredoc_end = _consume_heredoc(source, index)
            if heredoc_end is None:
                index += 2
            else:
                index = heredoc_end
        elif source[index] == '"':
            index = _consume_quoted_template(source, index)
        elif source.startswith("/*", index):
            end = source.find("*/", index + 2)
            index = len(source) if end == -1 else end + 2
        elif source[index] == "#" or source.startswith("//", index):
            newline = source.find("\n", index)
            index = len(source) if newline == -1 else newline
        elif source[index] == "{":
            depth += 1
            index += 1
        elif source[index] == "}":
            depth -= 1
            index += 1
            if depth == 0:
                return index
        else:
            index += 1
    return index


def _consume_heredoc(source: str, start: int) -> int | None:
    """Return the position after a heredoc, or None if this is not a heredoc."""
    match = HEREDOC_START.match(source, start)
    if not match:
        return None
    newline = source.find("\n", match.end())
    if newline == -1:
        return len(source)
    terminator = re.search(
        rf"(?m)^[ \t]*{re.escape(match.group(1))}[ \t]*\r?$",
        source[newline + 1 :],
    )
    return None if not terminator else newline + 1 + terminator.end()


def _mask_hcl_comments_and_strings(source: str) -> str:
    """Blank comments and strings while preserving newlines and HCL structure."""
    masked = list(source)

    def blank(start: int, end: int, preserve_newlines: bool = True) -> None:
        for position in range(start, end):
            if not preserve_newlines or masked[position] not in "\r\n":
                masked[position] = " "

    index = 0
    while index < len(source):
        if source[index] == '"':
            end = _consume_quoted_template(source, index)
            blank(index, end)
            index = end
        elif source[index] == "#" or source.startswith("//", index):
            newline = source.find("\n", index)
            end = len(source) if newline == -1 else newline
            blank(index, end)
            index = end
        elif source.startswith("/*", index):
            close = source.find("*/", index + 2)
            end = len(source) if close == -1 else close + 2
            blank(index, end, preserve_newlines=False)
            index = end
        elif source.startswith("<<", index):
            end = _consume_heredoc(source, index)
            if end is None:
                index += 1
            else:
                blank(index, end)
                index = end
        else:
            index += 1
    return "".join(masked)


def _skip_trivia(source: str, index: int) -> int:
    """Skip whitespace and HCL comments between parts of a block header."""
    while index < len(source):
        if source[index].isspace():
            index += 1
        elif source.startswith("/*", index):
            close = source.find("*/", index + 2)
            if close == -1:
                return len(source)
            index = close + 2
        elif source[index] == "#" or source.startswith("//", index):
            newline = source.find("\n", index)
            if newline == -1:
                return len(source)
            index = newline + 1
        else:
            break
    return index


def _variable_headers(source: str, active_source: str):
    """Yield (name, opening brace) for top-level variable blocks."""
    for match in VARIABLE_KEYWORD.finditer(active_source):
        keyword_start = match.start()
        if active_source[:keyword_start].count("{") != active_source[:keyword_start].count("}"):
            continue

        index = _skip_trivia(source, match.end())
        if index >= len(source):
            continue
        if source[index] == '"':
            label_start = index + 1
            index = label_start
            escaped = False
            while index < len(source):
                if escaped:
                    escaped = False
                elif source[index] == "\\":
                    escaped = True
                elif source[index] == '"':
                    break
                index += 1
            if index >= len(source):
                continue
            name = source[label_start:index]
            index += 1
        else:
            label = IDENTIFIER.match(source, index)
            if not label:
                continue
            name = label.group(0)
            index = label.end()

        index = _skip_trivia(source, index)
        if index < len(source) and source[index] == "{" and active_source[index] == "{":
            yield name, index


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
    for name, opening_brace in _variable_headers(source, active_source):
        if not SECRET_NAME.search(name):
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
    def assert_secret_variable_is_reported(self, source: str):
        self.assertEqual(
            _sensitive_variable_errors(source, Path("example.tf")),
            ["example.tf: variable 'api_client_secret' must set sensitive = true"],
        )

    def test_secret_variable_without_sensitive_is_reported(self):
        self.assert_secret_variable_is_reported(
            'variable "api_client_secret" {\n  type = string\n}\n'
        )

    def test_secret_variable_after_another_declaration_is_checked(self):
        source = (
            'variable "region" {\n  type = string\n}\n'
            'variable "api_client_secret" {\n  type = string\n}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_unquoted_secret_variable_label_is_checked(self):
        self.assert_secret_variable_is_reported(
            "variable api_client_secret {\n  type = string\n}\n"
        )

    def test_comments_between_header_parts_are_skipped(self):
        source = (
            '/* leading comment */ variable /* before label */ '
            '"api_client_secret" /* before brace */ {\n  type = string\n}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_comment_before_variable_keyword_is_skipped(self):
        self.assert_secret_variable_is_reported(
            '/* header note */\nvariable "api_client_secret" {\n  type = string\n}\n'
        )

    def test_nested_strings_in_interpolation_do_not_hide_later_variables(self):
        source = (
            'locals { text = "\x24{join(\"/*\", [\"a\", \"b\"])}" }\n'
            'variable "api_client_secret" {\n  type = string\n}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_nested_strings_in_template_directives_do_not_hide_later_variables(self):
        source = (
            'locals { text = "%{ if startswith("/*", "/") }yes%{ endif }" }\n'
            'variable "api_client_secret" {\n  type = string\n}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_heredoc_comment_text_in_interpolation_does_not_hide_later_variables(self):
        source = (
            'locals { text = "\x24{join(<<EOT\n/*\nEOT\n, ["a", "b"])}" }\n'
            'variable "api_client_secret" {\n  type = string\n}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_commented_out_sensitive_setting_is_reported(self):
        source = (
            'variable "api_client_secret" {\n'
            '  /*\n  sensitive = true\n  */\n'
            '}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_block_comment_cannot_split_sensitive_true_expression(self):
        source = (
            'variable "api_client_secret" {\n'
            '  sensitive = true /* note\n'
            '*/ == false\n'
            '}\n'
        )
        self.assert_secret_variable_is_reported(source)

    def test_sensitive_text_in_a_string_is_not_a_setting(self):
        self.assert_secret_variable_is_reported(
            'variable "api_client_secret" {\n  description = "sensitive = true"\n}\n'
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
