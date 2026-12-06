"""Supply current edit semantics to immutable protocol-v1 images."""

from functools import cache
from importlib.resources import files

# Keep the image's action binding, inventory checks, guarded write and commit protocol.
_ENTRY = """
from coding_harness.runtime import sandbox_worker as worker
from coding_harness.tools.schema import EditFile, normalize

if not hasattr(worker, 'diff_preview'):
    original_execute = worker.WorkspaceTools.execute
    def execute(self, request):
        action = normalize(request.action.tool_name, request.action.arguments)
        if (action.tool_name != 'edit_file'
                or action.arguments_hash != request.action.arguments_hash):
            raise worker.WorkerError('ACTION_HASH_MISMATCH')
        edit = EditFile.model_validate(action.arguments)
        before = self.read_bytes(edit.path)[0] if edit.operation != 'create' else b''
        modes = []
        worker.replace_text = lambda original, edits: replace_text(original, edits, modes)
        result = original_execute(self, request)
        if result.status == 'succeeded' and edit.operation != 'delete':
            result.data.update(diff_preview(before, self.read_bytes(edit.path)[0]))
            if modes:
                result.data['match_mode'] = modes[0] if len(set(modes)) == 1 else modes
        return worker.bounded_preview(result)
    worker.ReplacementError = ReplacementError
    worker.WorkspaceTools.execute = execute
raise SystemExit(worker.main())
"""


@cache
def edit_command() -> list[str]:
    source = files("coding_harness.tools").joinpath("replacements.py").read_text("utf8")
    return ["python", "-I", "-c", source + _ENTRY]
