"""Entrée du programme : un JSON sur l'entrée standard, un JSON sur la sortie."""
import contextlib
import json
import sys

from truesight_pointeuse.lecture import run


def main(argv=None, stdin=sys.stdin, stdout=sys.stdout):
    try:
        request = json.loads(stdin.read())
        if not isinstance(request, dict):
            raise ValueError("la demande doit être un objet JSON")
    except Exception:  # noqa: BLE001
        return 2
    # pyzk écrit parfois sur stdout sans prévenir (« WRN: ... ») : pendant la
    # lecture, tout ce qui part sur stdout est détourné vers stderr, pour que la
    # sortie ne contienne QUE le JSON.
    with contextlib.redirect_stdout(sys.stderr):
        resultat = run(request)
    # ensure_ascii (défaut) : sortie pure ASCII, insensible à la page de code
    # de Windows (cp1252) quand la sortie est un tube.
    stdout.write(json.dumps(resultat))
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
