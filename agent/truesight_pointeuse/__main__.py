"""Entrée du programme : un JSON sur l'entrée standard, un JSON sur la sortie."""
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
    stdout.write(json.dumps(run(request), ensure_ascii=False))
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
