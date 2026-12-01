"""Run in a clean environment containing only api/requirements.txt, never test extras."""
import ast
import importlib
import importlib.util
from pathlib import Path
import sys

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
spec=importlib.util.spec_from_file_location('vps_control_api_runtime',root/'api/main.py')
module=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=module
spec.loader.exec_module(module)

# Startup hooks may defer imports until Linux lifespan entry. Check them without
# starting services, sending notifications, or writing to the host's data folder.
source=ast.parse((root/'api/main.py').read_text(encoding='utf-8'))
lifespan=next(node for node in source.body if isinstance(node,ast.AsyncFunctionDef) and node.name=='lifespan')
for node in ast.walk(lifespan):
    if isinstance(node,ast.Import):
        for alias in node.names:importlib.import_module(alias.name)
    elif isinstance(node,ast.ImportFrom) and node.module:
        importlib.import_module('.'*node.level+node.module,package='api')
print('Production API and startup imports verified')
