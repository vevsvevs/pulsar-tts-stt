"""Build-time compatibility fix for eng-to-ipa 0.0.2 on Python 3.12."""

import ast
import sysconfig
import warnings
from pathlib import Path

package = Path(sysconfig.get_path("purelib")) / "eng_to_ipa"
for module, count in (("transcribe", 2), ("stress", 4), ("syllables", 1)):
    path = package / f"{module}.py"
    original = path.read_text()
    # Read the original once to verify exactly the known regex literals.
    with warnings.catch_warnings(record=True) as issues:
        warnings.simplefilter("always", SyntaxWarning)
        before = ast.parse(original, str(path))
    if len(issues) != count or any(
        item.category is not SyntaxWarning or r"invalid escape sequence '\d'" not in str(item.message)
        for item in issues
    ):
        raise RuntimeError(f"Review upstream changes to {path}")
    fixed = original.replace(r'"\d"', r'r"\d"').replace(r'"\d*"', r'r"\d*"')
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        after = ast.parse(fixed, str(path))
        compile(fixed, str(path), "exec")
    if ast.dump(before) != ast.dump(after):
        raise RuntimeError(f"Regex semantics changed in {path}")
    path.write_text(fixed)
    print(f"Verified eng_to_ipa.{module} · {count} literals, unchanged AST")
