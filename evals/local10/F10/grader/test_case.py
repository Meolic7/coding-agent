import ast
from pathlib import Path
from normalizers import clean_user, clean_group

def test_single_shared_normalization_implementation():
    tree = ast.parse(Path("normalizers.py").read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body
                 if isinstance(node, ast.FunctionDef)}
    assert "_normalize" in functions
    calls = [node.func.attr for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
    assert calls.count("strip") == 1 and calls.count("casefold") == 1
    for name in ("clean_user", "clean_group"):
        assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                   and node.func.id == "_normalize" for node in ast.walk(functions[name]))

def test_unicode_empty_and_normal_behavior():
    for function in (clean_user, clean_group):
        assert function(" Straße ") == "strasse"
        assert function("  ") == ""
        assert function(" Ada ") == "ada"
