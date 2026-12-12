"""shell_function, which the guest tests import to execute one checked-in shell function."""


def shell_function(script, name):
    """Extract the checked-in function body to execute it, not a test rewrite."""
    start = script.index(f"{name}() {{")
    first_line_end = script.index("\n", start)
    if script[start:first_line_end].endswith("}"):
        return script[start:first_line_end]
    return script[start : script.index("\n}\n", start) + 2]
