# truesight-pointeuse

Petit programme qui lit une pointeuse ZKTeco avec la bibliothèque **pyzk 0.9**
(licence **GPL-2.0**, texte dans `COPYING`). Il est séparé de l'agent TrueSight :
l'agent le lance comme processus enfant, sans jamais importer `zk` ni ce paquet,
et ce paquet n'importe rien de `truesight_agent`. Ce programme est lui-même
distribué sous GPL-2.0.

## Entrée (un JSON sur l'entrée standard)

`{ip, port, comm_key, timeout_s, mode: "lecture"|"identification",
target_device_time: "YYYY-MM-DD HH:MM:SS"|null, set_clock, clock_threshold_s}`

La Comm Key passe par l'entrée standard, jamais en ligne de commande.

## Sortie (UN JSON sur la sortie standard, rien d'autre)

`{ok, error_kind, message, serial, device_name, firmware, platform, device_time,
clock_offset_s, clock_set, record_count, record_capacity, user_count}` et, en
mode `lecture` seulement, `users: [{user_id, name}]` et
`records: [{user_id, time, verify, state}]` (ordre de la pointeuse).

`error_kind` : `pointeuse_injoignable`, `pointeuse_refuse` (Comm Key),
`pointeuse_erreur`. Code de sortie 0 dès qu'un JSON est écrit, 2 si l'entrée
est illisible. L'heure de la pointeuse n'est remise à l'heure que si
`set_clock` est vrai et que l'écart dépasse `clock_threshold_s`.
