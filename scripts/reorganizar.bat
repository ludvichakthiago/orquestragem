@echo off
cd /d "%~dp0.."
echo Projeto ja organizado. Validando caminhos sem mover ou excluir arquivos.
python -I -B -m unittest discover -s tests
if errorlevel 1 exit /b 1
node tests/vram.cjs
