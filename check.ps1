$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Create .venv and install requirements.txt first.' }
& $python -c "import ast,pathlib; [ast.parse(p.read_text(encoding='utf-8-sig'), filename=str(p)) for p in pathlib.Path('.').glob('*.py')]; print('Syntax OK')"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $python 05_Fluent241_mesh_optimizer.py --self-test
exit $LASTEXITCODE
