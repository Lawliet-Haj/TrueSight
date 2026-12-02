"""L'agent (truesight_agent) n'importe jamais pyzk (`zk`, GPL) ni le programme de lecture
(`truesight_pointeuse`) : il le LANCE en processus séparé et lit sa sortie JSON."""
import ast
import pathlib
import subprocess
import sys
import warnings

AGENT = pathlib.Path(__file__).resolve().parent.parent
INTERDITS = {"zk", "truesight_pointeuse"}


def imports_interdits(source: str, nom: str = "<source>") -> list:
    """Modules interdits importés par `source` : import, from … import, importlib."""
    trouves = []
    with warnings.catch_warnings():  # séquences d'échappement d'autres modules : sans objet ici
        warnings.simplefilter("ignore", (DeprecationWarning, SyntaxWarning))
        arbre = ast.parse(source, nom)
    for noeud in ast.walk(arbre):
        if isinstance(noeud, ast.Import):
            modules = [alias.name for alias in noeud.names]
        elif isinstance(noeud, ast.ImportFrom):
            modules = [noeud.module or ""] if noeud.level == 0 else []
        elif isinstance(noeud, ast.Call):
            f = noeud.func
            appel = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            premier = noeud.args[0] if noeud.args else None
            if (appel in ("import_module", "__import__") and isinstance(premier, ast.Constant)
                    and isinstance(premier.value, str)):
                modules = [premier.value]
            else:
                continue
        else:
            continue
        trouves += [m for m in modules if m.split(".")[0] in INTERDITS]
    return trouves


def test_scanner_detects_forbidden_imports():
    for source in ("import zk", "from zk import ZK", "import zk.base as b",
                   "import truesight_pointeuse.lecture", "from truesight_pointeuse import lecture",
                   "importlib.import_module('zk')", "__import__('truesight_pointeuse')"):
        assert imports_interdits(source), source
    # Un nom de module dans une chaîne (ligne de commande du sous-processus) est permis.
    assert imports_interdits("import zipfile\nfrom . import zk\n"
                             "cmd = ['python', '-m', 'truesight_pointeuse']") == []


def test_agent_package_never_imports_pyzk_nor_reader():
    fautifs = {}
    for fichier in sorted((AGENT / "truesight_agent").rglob("*.py")):
        trouves = imports_interdits(fichier.read_text(encoding="utf-8"), str(fichier))
        if trouves:
            fautifs[str(fichier.relative_to(AGENT))] = trouves
    assert fautifs == {}


def test_loading_the_agent_loads_neither_module():
    code = ("import sys, truesight_agent.runner, truesight_agent.pointeuse.worker, "
            "truesight_agent.pointeuse.tache, truesight_agent.pointeuse.lecteur; "
            "print(sorted(m for m in sys.modules "
            "if m.split('.')[0] in ('zk', 'truesight_pointeuse')))")
    res = subprocess.run([sys.executable, "-c", code], cwd=AGENT, capture_output=True,
                         text=True, timeout=120)
    assert res.returncode == 0, res.stderr[-800:]
    assert res.stdout.strip().splitlines()[-1] == "[]"
